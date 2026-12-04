"""Behavior tests for the batch archive recompression script."""
import contextlib
import io
import json
import os
from pathlib import Path
import random
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import recompress_stateless_input_batches as tool

FAKE_CLI = Path(__file__).with_name('fake_stateless_inputs_cli.py')
OLD = ['100-199.tar.zst', '200-299.tar.zst', '300-399.tar.zst']
NEW = '400-499.tar.zst'


def batch_tar(start):
    """A small tar shaped like a batch: fixtures that repeat each other and a manifest."""
    shared = random.Random(start).randbytes(100_000)
    files = {f'blockchain_tests_engine/{start + i}.json': shared + bytes([i]) for i in range(3)}
    files['.meta/manifest.json'] = json.dumps({'batchStartBlock': start}).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


@unittest.skipUnless(shutil.which('zstd'), 'needs the zstd CLI')
class RecompressTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'out' / 'testnet'
        self.batches = self.root / 'exports' / 'batches'
        self.bucket = self.base / 'bucket'
        self.work = self.base / 'out' / 'recompress'
        self.batches.mkdir(parents=True)
        self.config = self.base / 'config.toml'
        self.config.write_text(f'network = "testnet"\nout_root = "{self.base / "out"}"\n')

        # The old archives are written like `export` did before: level 3, streamed, no checksum.
        for name in OLD:
            self.write_archive(name, ['zstd', '-3', '--no-check', '-q', '-c'])
        self.write_archive(NEW, tool.COMPRESS)
        self.original = {name: (self.batches / name).read_bytes() for name in [*OLD, NEW]}
        self.tars = {name: tool.tar_sha256(self.batches / name) for name in OLD}
        self.fake('export')
        self.fake('publish')
        self.original_index = (self.root / 'batches.jsonl').read_text()
        (self.base / 'calls').unlink()

    def write_archive(self, name, command):
        with open(self.batches / name, 'wb') as out:
            subprocess.run(command, input=batch_tar(int(name.split('-')[0])), stdout=out, check=True)

    def fake(self, command):
        subprocess.run([sys.executable, str(FAKE_CLI), command, str(self.base)], check=True)

    def calls(self):
        path = self.base / 'calls'
        return path.read_text().split() if path.exists() else []

    def argv(self, *extra):
        fake = f'{shlex.quote(sys.executable)} {shlex.quote(str(FAKE_CLI))}'
        return [
            '--config', str(self.config), '--public-url', self.bucket.as_uri(),
            '--export-command', f'{fake} export {shlex.quote(str(self.base))}',
            '--publish-command', f'{fake} publish {shlex.quote(str(self.base))}',
            '--min-ratio', '0', '--max-ratio', '10', '--min-available-gib', '0',
            '--max-swap-gib', '1e9', '--max-memory-pressure', '100', '--min-free-gib', '0',
            '--retry-pause', '0', *extra,
        ]

    def run_tool(self, *extra):
        self.output = io.StringIO()
        with contextlib.redirect_stdout(self.output):
            return tool.main(self.argv(*extra))

    def recompressor(self):
        recompressor = tool.Recompressor(tool.parse_args(self.argv()))
        for directory in (recompressor.staging, recompressor.old, recompressor.snapshots):
            directory.mkdir(parents=True, exist_ok=True)
        return recompressor

    def stage(self, recompressor, name):
        with contextlib.redirect_stdout(io.StringIO()):
            recompressor.stage(name, tool.read_batches(self.root / 'batches.jsonl')[name])

    def is_recompressed(self, name):
        return tool.frame_header(self.batches / name) == (1 << 27, True)

    def assert_recompressed_and_published(self, names):
        catalog = tool.read_batches(self.root / 'batches.jsonl')
        for name in names:
            path = self.batches / name
            self.assertTrue(self.is_recompressed(name), name)
            self.assertEqual(tool.tar_sha256(path), self.tars[name])
            self.assertEqual((self.work / 'old' / name).read_bytes(), self.original[name])
            self.assertEqual(catalog[name]['byteLength'], path.stat().st_size)
            self.assertEqual(catalog[name]['sha256'], '0x' + tool.file_sha256(path))
            self.assertEqual((self.bucket / 'exports' / 'batches' / name).read_bytes(), path.read_bytes())
        for name in tool.CATALOG_FILES:
            self.assertEqual((self.bucket / name).read_bytes(), (self.root / name).read_bytes())
        self.assertEqual(os.listdir(self.work / 'staging'), [])

    def assert_untouched(self, names):
        for name in names:
            self.assertEqual((self.batches / name).read_bytes(), self.original[name])
            self.assertEqual((self.bucket / 'exports' / 'batches' / name).read_bytes(), self.original[name])

    def test_recompresses_the_old_archives_in_chunks_and_publishes_them(self):
        self.assertEqual(tool.frame_header(self.batches / OLD[0]), (1 << 21, False))

        self.assertEqual(self.run_tool('--chunk-size', '2'), 0)

        self.assert_recompressed_and_published(OLD)
        self.assertEqual(self.calls(), ['export', 'publish', 'export', 'publish'])
        # An archive that already has the window is not rewritten or kept as old.
        self.assert_untouched([NEW])
        self.assertFalse((self.work / 'old' / NEW).exists())
        # Only the size and sha256 of the three batches changed in the catalog.
        before = [json.loads(line) for line in self.original_index.splitlines()]
        after = [json.loads(line) for line in (self.root / 'batches.jsonl').read_text().splitlines()]
        for entry in before + after:
            del entry['byteLength'], entry['sha256']
        self.assertEqual(after, before)

    def test_second_run_does_nothing(self):
        self.assertEqual(self.run_tool(), 0)
        (self.base / 'calls').unlink()
        published = {name: (self.batches / name).stat().st_mtime_ns for name in OLD}

        self.assertEqual(self.run_tool(), 0)

        self.assertEqual(self.calls(), [])
        self.assertEqual({name: (self.batches / name).stat().st_mtime_ns for name in OLD}, published)

    def test_dry_run_lists_the_work_and_touches_nothing(self):
        self.assertEqual(self.run_tool('--dry-run'), 0)

        for name in OLD:
            self.assertIn(f'would recompress {name}', self.output.getvalue())
        self.assertNotIn(NEW, self.output.getvalue())
        self.assertFalse(self.work.exists())
        self.assertEqual(self.calls(), [])
        self.assert_untouched(OLD)

    def test_only_recompresses_the_named_batches(self):
        self.assertEqual(self.run_tool('--only', '200-299'), 0)

        self.assert_recompressed_and_published([OLD[1]])
        self.assert_untouched([OLD[0], OLD[2]])
        self.assertEqual(self.run_tool('--only', '900-999'), 1)

    def test_run_that_died_while_staging_is_resumed(self):
        recompressor = self.recompressor()
        self.stage(recompressor, OLD[0])
        staged = (self.work / 'staging' / OLD[0]).stat().st_ino
        (self.work / 'staging' / f'{OLD[1]}.part').write_bytes(b'half an archive')
        with open(self.work / 'state.jsonl', 'a') as journal:
            journal.write('{"at": "2026-01-01T00:00:00Z", "event": "sta')

        self.assertEqual(self.run_tool(), 0)

        self.assert_recompressed_and_published(OLD)
        # The archive staged by the first run is the one put in place.
        self.assertEqual((self.batches / OLD[0]).stat().st_ino, staged)

    def test_run_that_died_after_swapping_is_finished_by_the_next_one(self):
        recompressor = self.recompressor()
        for name in OLD[:2]:
            self.stage(recompressor, name)
            recompressor.swap(name)

        self.assertEqual(self.run_tool(), 0)

        self.assert_recompressed_and_published(OLD)
        self.assertEqual(self.calls(), ['export', 'publish', 'export', 'publish'])

    def test_old_archives_are_put_back_when_export_writes_an_unexpected_catalog(self):
        (self.base / 'mode').write_text('export-wrong-once')

        self.assertEqual(self.run_tool(), 1)

        self.assert_untouched(OLD)
        self.assertEqual(self.calls(), ['export', 'export'])
        self.assertEqual((self.root / 'batches.jsonl').read_text(), self.original_index)
        self.assertEqual(sorted(os.listdir(self.work / 'staging')), OLD)
        self.assertEqual(os.listdir(self.work / 'old'), [])
        # The staged archives are used by the next run.
        self.assertEqual(self.run_tool(), 0)
        self.assert_recompressed_and_published(OLD)

    def test_old_archives_are_put_back_when_export_fails(self):
        (self.base / 'mode').write_text('export-fails')

        self.assertEqual(self.run_tool(), 1)

        self.assert_untouched(OLD)
        self.assertNotIn('publish', self.calls())

    def test_error_while_swapping_leaves_a_catalog_that_describes_the_archives(self):
        recompressor = self.recompressor()
        for name in OLD[:2]:
            self.stage(recompressor, name)
        replace, swapped = os.replace, []

        def replace_once(source, target):
            if swapped:
                raise OSError('no more renames')
            swapped.append(target)
            replace(source, target)

        with (mock.patch.object(tool.os, 'replace', replace_once), self.assertRaises(OSError),
              contextlib.redirect_stdout(io.StringIO())):
            recompressor.commit(OLD[:2])

        self.assertEqual([self.is_recompressed(name) for name in OLD], [True, False, False])
        catalog = tool.read_batches(self.root / 'batches.jsonl')
        for name in OLD:
            self.assertEqual(catalog[name]['sha256'], '0x' + tool.file_sha256(self.batches / name))
        self.assertEqual(self.calls(), ['export'])
        self.assertEqual(self.run_tool(), 0)
        self.assert_recompressed_and_published(OLD)

    def test_failed_publish_stops_the_run_and_the_next_one_finishes_it(self):
        (self.base / 'mode').write_text('publish-fails')

        self.assertEqual(self.run_tool(), 1)

        # The local side is consistent, and the bucket still has the old archives.
        self.assertTrue(all(self.is_recompressed(name) for name in OLD))
        self.assertEqual(self.calls(), ['export'] + ['publish'] * tool.ATTEMPTS)
        for name in OLD:
            self.assertEqual((self.bucket / 'exports' / 'batches' / name).read_bytes(), self.original[name])
        (self.base / 'mode').unlink()
        self.assertEqual(self.run_tool(), 0)
        self.assert_recompressed_and_published(OLD)

    def assert_bad_publish_stops_the_run(self, mode):
        (self.base / 'mode').write_text(mode)

        self.assertEqual(self.run_tool(), 1)

        self.assertIn('checking the public', self.output.getvalue())
        self.assertNotIn('"verified"', (self.work / 'state.jsonl').read_text())
        (self.base / 'mode').unlink()
        self.assertEqual(self.run_tool(), 0)
        self.assert_recompressed_and_published(OLD)

    def test_public_archive_that_differs_from_the_local_one_stops_the_run(self):
        self.assert_bad_publish_stops_the_run('publish-truncates')

    def test_public_catalog_that_differs_from_the_local_one_stops_the_run(self):
        self.assert_bad_publish_stops_the_run('publish-skips-catalog')

    def test_size_outside_the_expected_range_stops_before_swapping(self):
        self.assertEqual(self.run_tool('--max-ratio', '0.001'), 1)

        self.assertIn('outside', self.output.getvalue())
        self.assert_untouched(OLD)
        self.assertEqual(self.calls(), [])

    def test_archive_that_is_not_the_one_in_the_catalog_is_refused(self):
        self.write_archive(OLD[0], ['zstd', '-5', '--no-check', '-q', '-c'])

        self.assertEqual(self.run_tool(), 1)

        self.assertIn('is not the archive that batches.jsonl describes', self.output.getvalue())
        self.assert_untouched(OLD[1:])
        self.assertEqual(self.calls(), [])

    def test_archive_that_changed_after_staging_is_not_swapped(self):
        recompressor = self.recompressor()
        self.stage(recompressor, OLD[0])
        os.utime(self.batches / OLD[0], ns=(1, 1))

        with self.assertRaises(tool.Failure), contextlib.redirect_stdout(io.StringIO()):
            recompressor.commit([OLD[0]])

        self.assert_untouched(OLD)
        self.assertEqual(self.calls(), [])

    def test_stop_file_stops_the_run_before_it_swaps_anything(self):
        self.work.mkdir()
        (self.work / 'STOP').touch()

        self.assertEqual(self.run_tool(), 0)

        self.assert_untouched(OLD)
        self.assertEqual(self.calls(), [])
        (self.work / 'STOP').unlink()
        self.assertEqual(self.run_tool(), 0)
        self.assert_recompressed_and_published(OLD)


if __name__ == '__main__':
    unittest.main()
