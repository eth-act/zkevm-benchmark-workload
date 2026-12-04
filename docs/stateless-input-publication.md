# Stateless Fixture Publication

This guide describes how to publish benchmark-ready stateless fixture batches as a public R2 dataset.

## Public Dataset Shape

R2 public buckets do not provide directory listing, so share the generated HTML page rather than the bucket or prefix root:

```text
https://<public-host>/<prefix>/<network>/index.html
```

`<prefix>` and `<network>` are the `[r2] prefix` and `network` config values. The
Sepolia dataset lives under `testnets/sepolia/`.

The public dataset is batch-first. Users should download complete `.tar.zst` batch archives from:

```text
exports/batches/<start>-<end>.tar.zst
```

Each archive contains directly executable EEST `blockchain_test_engine` fixtures
under `blockchain_tests_engine/` and describes them in `.meta/manifest.json`.
Individual fixtures are not published as standalone public objects.

Archives are compressed with zstd level 1, a 128 MiB window and long distance
matching. Most of a batch's redundancy is between fixtures, and a fixture is
several megabytes, so the window matters much more than the level. 128 MiB is
the largest window `zstd -d` and `tar --zstd` accept without `--long`, so
extraction needs no flags and about 135 MB of memory. The settings are constants
in `crates/witness-generator-spec-cli/src/export.rs`.

## Generated Catalog Files

Running `witness-generator-spec-cli export` rebuilds these files at the network root:

- `index.html`: human-readable landing page with download examples and a batch table.
- `manifest.json`: dataset summary, the `testsZkevmVersion` every batch follows, and paths to all public metadata files.
- `batches.jsonl`: one completed batch archive per line, each with its `testsZkevmVersion`.
- `SHA256SUMS`: checksums for completed batch archives.

The generated links are relative, so the same catalog works with an `r2.dev` development URL or a custom domain.

The exporter keeps private derived metadata in `exports/catalog-cache.json`.
Unchanged archives are reused when their path, byte length, and modification
time match, so routine catalog rebuilds do not decompress or checksum every
archive. The cache is not published to R2 and can be deleted safely; the next
export seeds it from a valid `batches.jsonl` or inspects any unresolved
archives.

## Operator Flow

Schema v3 artifacts are EEST `blockchain_test_engine` fixtures with the
`tests-zkevm@v21` stateless input layout. Within v21, `tests-zkevm@v21.0.7`
changed how the output's `new_payload_request_root` is computed but kept the
input encoding, so each artifact records the release it follows in
`testsZkevmVersion`. An artifact without it was collected for v21.0.6 or older
and carries the old root. Schema v3 does not read schema v2
artifacts, which are `blockchain_test` fixtures with the `tests-zkevm@v0.8.4`
layout. Both layouts share the `0x1501` input schema id, so the id cannot tell
them apart. Keep each layout in its own network directory. The schema v2
`glamsterdam-devnet-8` data stays under `devnets/glamsterdam-devnet-8/`, and
Sepolia collection starts fresh under `testnets/sepolia/`. If the input layout
changes again, start a new network directory.

Generate one benchmark-ready fixture without starting the collector:

```bash
cargo run -p witness-generator-spec-cli --release -- generate \
    --cl-url http://127.0.0.1:3500 \
    --el-url http://127.0.0.1:8545 \
    --out block.json
```

Collect live stateless fixtures. The collector starts at the chain tip and collects
every block from there onward in order, with up to `max_concurrency` blocks fetched
at a time:

```bash
cargo run -p witness-generator-spec-cli --release -- collect \
    --config /etc/witness-generator-spec-cli/sepolia.toml
```

Export complete local block ranges and rebuild the public catalog:

```bash
cargo run -p witness-generator-spec-cli --release -- export \
    --config /etc/witness-generator-spec-cli/sepolia.toml
```

Publish batch archives and catalog files to R2:

```bash
cargo run -p witness-generator-spec-cli --release -- publish-r2 \
    --config /etc/witness-generator-spec-cli/sepolia.toml
```

If `publish-r2` reports a missing public catalog file, run `export` first.

### Moving to a new tests-zkevm release

The CLI reads and writes only artifacts for the release in `TESTS_ZKEVM_VERSION`
(`crates/witness-generator-spec-cli/src/artifact.rs`), which follows the
ere-guests pin. After a bump that changes the output root, `export` rejects the
artifacts collected before it, and the catalog rejects archives built from them.
`migrate` recomputes the root of every artifact from its stateless input and
records the new version. It leaves current artifacts alone, so it can run while
the collector is writing new ones. Stop the exporter and publisher first:

```bash
sudo systemctl stop witness-exporter.timer witness-publisher.timer
```

Then migrate one range, check it, and migrate the rest. `--dry-run` only counts
the artifacts that would change. Each artifact takes about 0.1 s of one core, so
use `--jobs` on a large dataset:

```bash
sudo -u stateless-inputs RUST_LOG=info /usr/local/bin/witness-generator-spec-cli migrate \
    --config /etc/witness-generator-spec-cli/sepolia.toml \
    --from-block 11856000 --to-block 11856999
sudo -u stateless-inputs RUST_LOG=info /usr/local/bin/witness-generator-spec-cli migrate \
    --config /etc/witness-generator-spec-cli/sepolia.toml --jobs 4
```

`migrate` logs each artifact it can't fix, leaves it as it was, and exits with an
error at the end. Then rebuild every archive and the catalog with
`export --force`, publish, and start the timers again. A batch takes about 8 s
of one core to export, so pass `--jobs` here too. Each job needs about 205 MB of
memory for the compressor. The archive checksums change, so `batches.jsonl` and
`SHA256SUMS` change too.

```bash
sudo -u stateless-inputs RUST_LOG=info flock /data/stateless-inputs/.export-publish.lock \
    /usr/local/bin/witness-generator-spec-cli export \
    --config /etc/witness-generator-spec-cli/sepolia.toml --force --jobs 4
```

### Recompressing archives written before the 128 MiB window

Archives exported before #339 were written with zstd level 3, and are about 3.5
times larger than the ones `export` writes now.
`scripts/recompress_stateless_input_batches.py` rewrites them with the current
settings. Only the compression changes. The tar inside each archive stays byte
for byte the same, and so do the file names. The size and sha256 of each archive
change, so `batches.jsonl`, `SHA256SUMS`, `manifest.json` and `index.html`
change too.

The script works on the local archives and leaves the catalog and the uploads
to `export` and `publish-r2`. It replaces the archives in chunks, and for each
chunk it runs both commands while holding the lock of the exporter and publisher
units, so the timers can stay enabled. Before it replaces an archive, it checks
that the new one decompresses to the same tar, has a 128 MiB window and passes
`zstd -t`. After each publish it downloads the chunk from the public URL and
checks the size and sha256 of each archive.

It needs Python 3.11 or newer and the `zstd` CLI. Run it as the user of the
units, with the publisher's environment. `export` runs inside the same unit, so
give it the memory the exporter needs:

```bash
sudo install -m 755 scripts/recompress_stateless_input_batches.py /usr/local/bin/
sudo systemd-run --unit=recompress-batches --collect \
    --uid=stateless-inputs --gid=stateless-inputs \
    -p EnvironmentFile=/etc/witness-generator-spec-cli/r2.env \
    -p MemoryHigh=1536M -p MemoryMax=2G -p Nice=19 \
    -p KillMode=mixed -p TimeoutStopSec=30min \
    -E RUST_LOG=info \
    /usr/local/bin/recompress_stateless_input_batches.py \
    --config /etc/witness-generator-spec-cli/sepolia.toml \
    --public-url https://<public-host>/testnets/sepolia
journalctl -fu recompress-batches
```

`--dry-run` lists what a run would do, and `--only 12271000-12271099` limits it
to some batches. `systemctl stop recompress-batches` stops it once the chunk in
progress is published. With `KillMode=mixed` systemd signals only the script, so
the `export` or `publish-r2` in progress isn't interrupted. A run that stopped or
failed can be started again and continues where it left off, and a run over a
finished dataset does nothing.

The old archives are kept in `<out_root>/recompress/old`. To put one back, move
it over the new one under the lock and rebuild the catalog. The next publisher
run uploads it, and the script would recompress it again on its next run.

```bash
sudo -u stateless-inputs flock /data/stateless-inputs/.export-publish.lock sh -c '
    mv -f /data/stateless-inputs/recompress/old/12271000-12271099.tar.zst \
        /data/stateless-inputs/sepolia/exports/batches/ &&
    /usr/local/bin/witness-generator-spec-cli export \
        --config /etc/witness-generator-spec-cli/sepolia.toml'
```

Example systemd services and timers for this flow live in
[`crates/witness-generator-spec-cli/systemd`](../crates/witness-generator-spec-cli/systemd/README.md).

## User Download Examples

Download a batch archive from the generated HTML page:

```bash
curl -LO https://<public-host>/<prefix>/<network>/exports/batches/32500-32999.tar.zst
tar --zstd -xf 32500-32999.tar.zst
```

Verify checksums:

```bash
curl -LO https://<public-host>/<prefix>/<network>/SHA256SUMS
sha256sum -c SHA256SUMS
```

Inspect machine-readable metadata:

```bash
curl -fsSL https://<public-host>/<prefix>/<network>/manifest.json | jq
curl -fsSL https://<public-host>/<prefix>/<network>/batches.jsonl | head
```

Run an extracted batch directly with the benchmark runner:

```bash
cargo run -p ere-hosts --release -- --zkvms sp1 \
  stateless-validator --execution-client reth \
  --input-folder /path/to/extracted-batch
```

The runner detects the extracted `blockchain_tests_engine/` directory automatically.

## Local EEST Validation

Use [`scripts/validate-r2-stateless-inputs-with-eest.py`](../scripts/validate-r2-stateless-inputs-with-eest.py)
to validate published R2 batch archives against the EEST Amsterdam stateless
guest. The script downloads the selected batch archives, verifies the catalog
metadata, reads each `blockchain_tests_engine/**/*.json` fixture, checks its recorded
stateless input byte length, runs each input through EEST, and requires EEST's
complete output bytes to match the stored `statelessOutputBytes` exactly.

Prerequisites:

- Install [`uv`](https://docs.astral.sh/uv/).
- Check out `ethereum/execution-specs` next to this repository.
- Check out the EEST ref you want to validate against.

```bash
cd /path/to/parent
git clone https://github.com/ethereum/execution-specs.git
cd execution-specs
git fetch --tags
git checkout 'tests-zkevm@v21.0.7'
```

Use the release in the catalog's `testsZkevmVersion`. `tests-zkevm@v21.0.7`
validates only schema v3 batches that record `testsZkevmVersion` v21.0.7. It
rejects older v21 batches, whose output carries the old root, and the schema v2
`glamsterdam-devnet-8` batches.

From this repository root, run:

```bash
CATALOG_URL="https://pub-afa6b160acfb4919bda1d0e2a00b5b77.r2.dev/testnets/sepolia"
EEST_REF="tests-zkevm@v21.0.7"
EEST_DIR="../execution-specs"
SUMMARY_DIR="target/eest-r2-stateless-inputs"

mkdir -p "$SUMMARY_DIR"

uv run --project "$EEST_DIR" --with zstandard \
  python scripts/validate-r2-stateless-inputs-with-eest.py \
    --catalog-url "$CATALOG_URL" \
    --batch-count 1 \
    --summary-json "$SUMMARY_DIR/summary.json" \
    --summary-md "$SUMMARY_DIR/summary.md" \
    --eest-ref "$EEST_REF" \
    --eest-commit "$(git -C "$EEST_DIR" rev-parse HEAD)"

cat "$SUMMARY_DIR/summary.md"
```

The `uv run --project "$EEST_DIR"` part matters: the validator imports EEST's
Python modules from the `execution-specs` checkout while adding `zstandard` for
the compressed R2 artifacts. `--eest-ref` and `--eest-commit` are recorded in
the summaries for provenance; the script does not use them to check out EEST.

Useful selection options:

- `--batch-count N`: validate the latest `N` complete batches from
  `batches.jsonl`.
- `--block-number N`: validate the batch containing one block and only run the
  matching block artifact.
- `--max-artifacts N`: stop after `N` matching artifacts, useful for a fast
  smoke test.
- `--jobs N`: run EEST in `N` worker processes. The default is the CPU count.
  Each Sepolia block takes EEST several seconds to tens of seconds, so a
  100-block batch needs the parallelism.

For a quick local smoke test:

```bash
uv run --project "$EEST_DIR" --with zstandard \
  python scripts/validate-r2-stateless-inputs-with-eest.py \
    --catalog-url "$CATALOG_URL" \
    --batch-count 1 \
    --max-artifacts 1 \
    --summary-json "$SUMMARY_DIR/smoke.json" \
    --summary-md "$SUMMARY_DIR/smoke.md" \
    --eest-ref "$EEST_REF" \
    --eest-commit "$(git -C "$EEST_DIR" rev-parse HEAD)"
```

The JSON summary is intended for automation and contains full failure details.
The Markdown summary is intended for local inspection or GitHub Actions job
summaries.
