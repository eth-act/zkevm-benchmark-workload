"""Stand-in for `witness-generator-spec-cli export` and `publish-r2` in the recompression tests.

    fake_stateless_inputs_cli.py {export,publish} <dir>

`export` builds the catalog from the archives in `<dir>/out/testnet/exports/batches`, like the real
one. `publish` copies the archives and the catalog to `<dir>/bucket`. Each call is appended to
`<dir>/calls`, and `<dir>/mode` makes a call fail, write a wrong catalog or publish only a part.
"""
import json
import os
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recompress_stateless_input_batches import CATALOG_FILES, file_sha256, format_byte_size


def export(root: Path, wrong: bool) -> None:
    entries = []
    for path in (root / 'exports' / 'batches').glob('*.tar.zst'):
        start, end = (int(block) for block in path.name.removesuffix('.tar.zst').split('-'))
        entries.append({
            'schemaVersion': 3, 'network': 'testnet', 'batchStartBlock': start, 'batchEndBlock': end,
            'batchSize': end - start + 1, 'artifactCount': end - start + 1,
            'createdAt': f'2026-01-01T00:00:{start % 60:02}Z', 'byteLength': path.stat().st_size,
            'sha256': '0x' + file_sha256(path), 'path': f'exports/batches/{path.name}',
        })
    entries.sort(key=lambda entry: entry['batchStartBlock'])
    if wrong:
        entries[-1]['artifactCount'] += 1
    total = sum(entry['byteLength'] for entry in entries)
    cache = [{'modifiedAtUnixNanos': 0, 'batch': entry} for entry in entries]
    (root / 'exports' / 'catalog-cache.json').write_text(json.dumps(cache))
    (root / 'batches.jsonl').write_text(''.join(json.dumps(entry) + '\n' for entry in entries))
    (root / 'SHA256SUMS').write_text(''.join(
        f"{entry['sha256'][2:]}  {entry['path'].rsplit('/', 1)[-1]}\n" for entry in entries))
    (root / 'manifest.json').write_text(json.dumps(
        {'batches': {'count': len(entries), 'totalByteLength': total}}))
    rows = ''.join(f"<code>0x{entry['sha256'][2:18]}...</code>\n" for entry in entries)
    (root / 'index.html').write_text(f'<strong>{format_byte_size(total)}</strong>\n{rows}')


def publish(root: Path, bucket: Path, wanted: str) -> None:
    (bucket / 'exports' / 'batches').mkdir(parents=True, exist_ok=True)
    for path in (root / 'exports' / 'batches').glob('*.tar.zst'):
        target = bucket / 'exports' / 'batches' / path.name
        shutil.copy2(path, target)
        if wanted == 'publish-truncates':
            os.truncate(target, path.stat().st_size - 1)
    if wanted != 'publish-skips-catalog':
        for name in CATALOG_FILES:
            shutil.copy2(root / name, bucket / name)


def main() -> int:
    command, base = sys.argv[1], Path(sys.argv[2])
    mode = base / 'mode'
    wanted = mode.read_text() if mode.exists() else ''
    with open(base / 'calls', 'a') as calls:
        calls.write(command + '\n')
    if wanted == f'{command}-fails':
        return 1
    if command == 'export':
        export(base / 'out' / 'testnet', wanted == 'export-wrong-once')
        if wanted == 'export-wrong-once':
            mode.unlink()
    else:
        publish(base / 'out' / 'testnet', base / 'bucket', wanted)
    return 0


if __name__ == '__main__':
    sys.exit(main())
