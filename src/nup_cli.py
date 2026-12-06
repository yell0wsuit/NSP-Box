"""Optional local automation entry point, used by frozen NUP smoke checks."""
from pathlib import Path
import argparse,json,sys
import nup_tools as tools
import nsp_artwork
from artwork import artwork_bytes
from nup_format import PRESETS

def main(argv):
    parser=argparse.ArgumentParser(description='NSP Box NUP tools (experimental).')
    parser.add_argument('--nup-operation',required=True,choices=('pack','nsp-to-nup','extract','nup-to-nsp','inspect','verify','replace-artwork','inspect-storage','edit-storage','inspect-metadata','edit-metadata'))
    parser.add_argument('--input',type=Path,required=True);parser.add_argument('--output',type=Path)
    parser.add_argument('--preset',choices=tuple(PRESETS),default='Balanced')
    parser.add_argument('--large-files-raw',action=argparse.BooleanOptionalAction,default=True)
    parser.add_argument('--latest-snapshot',action=argparse.BooleanOptionalAction,default=True,help='Folder packing: keep one latest game snapshot; --no-latest-snapshot archives all game versions.')
    parser.add_argument('--verify',action=argparse.BooleanOptionalAction,default=True)
    parser.add_argument('--staging-dir',type=Path,help='Existing temporary storage folder for NUP-to-NSP (default: beside output).')
    parser.add_argument('--artwork',type=Path,help='Image for replace-artwork or edit-metadata (center square crop).')
    parser.add_argument('--title',help='Override title in populated NACP language slots.')
    parser.add_argument('--publisher',help='Override publisher in populated NACP language slots.')
    parser.add_argument('--display-version',help='Human-readable NACP version (15 UTF-8 bytes max).')
    parser.add_argument('--title-version',type=nsp_artwork.parse_title_version,help='Advanced: internal CNMT uint32 version (decimal or hex).')
    parser.add_argument('--storage-preset',action='store_true',help='Set all three storage fields to 0x4000 (test preset).')
    parser.add_argument('--user-save-size',type=nsp_artwork.parse_storage_size)
    parser.add_argument('--user-journal-size',type=nsp_artwork.parse_storage_size)
    parser.add_argument('--temporary-storage-size',type=nsp_artwork.parse_storage_size)
    parser.add_argument('--progress',action='store_true',help='Print conversion stage throughput and ETA to stderr.')
    parser.add_argument('--package-index',type=int);parser.add_argument('--result-json',type=Path)
    args=parser.parse_args(argv)
    try:
        op=args.nup_operation
        if args.staging_dir is not None and op!='nup-to-nsp':raise ValueError('--staging-dir is only supported for nup-to-nsp.')
        if op in ('pack','nsp-to-nup','extract','nup-to-nsp','replace-artwork','edit-storage','edit-metadata') and args.output is None:raise ValueError('Choose --output.')
        if args.artwork is not None and op not in ('replace-artwork','edit-metadata'):raise ValueError('--artwork requires replace-artwork or edit-metadata.')
        metadata={name:getattr(args,name) for name in nsp_artwork.METADATA_FIELDS if getattr(args,name) is not None}
        if (metadata or args.title_version is not None) and op!='edit-metadata':raise ValueError('Metadata options require edit-metadata.')
        storage = dict(nsp_artwork.STORAGE_PRESET) if args.storage_preset else {}
        storage.update({name: value for name, value in zip(nsp_artwork.STORAGE_FIELDS,
            (args.user_save_size,args.user_journal_size,args.temporary_storage_size)) if value is not None})
        if storage and op!='edit-storage':raise ValueError('Storage options require edit-storage.')
        if op=='inspect-metadata':result=nsp_artwork.inspect_metadata(args.input)
        elif op=='edit-metadata':
            def notify(stage,value):
                if args.progress and sys.stderr:print(f'{stage}: {value:.1f}%',file=sys.stderr,flush=True)
            result=nsp_artwork.replace_metadata(args.input,args.output,metadata,artwork=artwork_bytes(args.artwork) if args.artwork is not None else None,title_version=args.title_version,verify=args.verify,notify=notify)
        elif op=='inspect-storage':result=nsp_artwork.inspect_storage(args.input)
        elif op=='edit-storage':
            def notify(stage,value):
                if args.progress and sys.stderr:print(f'{stage}: {value:.1f}%',file=sys.stderr,flush=True)
            result=nsp_artwork.replace_storage(args.input,args.output,storage,verify=args.verify,notify=notify)
        elif op=='replace-artwork':
            if args.artwork is None:raise ValueError('Choose --artwork.')
            def notify(stage,value):
                if args.progress and sys.stderr:print(f'{stage}: {value:.1f}%',file=sys.stderr,flush=True)
            result=nsp_artwork.replace_artwork(args.input,args.output,artwork_bytes(args.artwork),verify=args.verify,notify=notify)
        elif op in ('pack','nsp-to-nup'):
            fn=tools.pack_folder if op=='pack' else tools.nsp_to_nup
            extra={'latest_snapshot':args.latest_snapshot} if op=='pack' else {}
            result=fn(args.input,args.output,level=PRESETS[args.preset],large_raw=args.large_files_raw,verify=args.verify,**extra)
        elif op=='extract':result=tools.extract(args.input,args.output,selection=None if args.package_index is None else [args.package_index])
        elif op=='nup-to-nsp':
            def metrics(stage,done,total,rate,eta,files):
                speed='--' if rate is None else f'{rate/1024**2:.1f} MiB/s'
                remaining='--' if eta is None else f'{eta:.0f}s'
                if sys.stderr:print(f'{stage}: {done}/{total} bytes, {speed}, stage ETA {remaining}',file=sys.stderr,flush=True)
            result=tools.nup_to_nsp(args.input,args.output,selection=args.package_index,verify=args.verify,staging_dir=args.staging_dir,metrics=metrics if args.progress else None)
        else:result=tools.inspect(args.input,verify=op=='verify')
        code=0
    except Exception as error:result={'error':str(error)};code=1
    if args.result_json:
        with args.result_json.open('x',encoding='utf-8') as f:json.dump(result,f,indent=2)
    if sys.stdout:print(json.dumps(result,indent=2))
    return code
