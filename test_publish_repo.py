from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('publish_repo', Path(__file__).with_name('publish-repo.py'))
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = 'lunaos-repo'
        self.package = 'example-1-1-any.pkg.tar.zst'
        (self.root / self.package).write_bytes(b'package contents')
        (self.root / (self.package + '.sig')).write_text('valid signature')
        digest = hashlib.sha256((self.root / self.package).read_bytes()).hexdigest()
        description = f'%FILENAME%\n{self.package}\n\n%SHA256SUM%\n{digest}\n'.encode()
        for suffix in ('db', 'files'):
            with tarfile.open(self.root / (self.repo + '.' + suffix), 'w:gz') as archive:
                entry = tarfile.TarInfo('example-1-1/desc')
                entry.size = len(description)
                archive.addfile(entry, io.BytesIO(description))
            (self.root / (self.repo + '.' + suffix + '.sig')).write_text('database signature')
        self.hashes = publisher.repository_files(self.root, self.repo)
        self.metadata = {name for name in self.hashes if name.startswith(self.repo + '.')}
        self.commands = []
        self.assets = {name: {'id': index, 'digest': 'sha256:' + digest}
                       for index, (name, digest) in enumerate(self.hashes.items(), 1)}
        self.remote = {name: (self.root / name).read_bytes() for name in self.hashes}
        self.catalog = self.repo + '.sha256.json'
        self.remote[self.catalog] = json.dumps(self.hashes).encode()
        self.env = {'GH_REPO': 'Lenuma-inc/lunaos-repo', 'AWS_BUCKET_NAME': 'bucket', 'AWS_ENDPOINT_URL': 'https://s3.test-region.example.test', 'AWS_REGION': ''}

    def release_command(self, args, **kwargs):
        self.commands.append(args)
        if args[:3] == ['gh', 'api', '--paginate']:
            output = '\n'.join(f"{asset['id']}\t{name}\t{asset['digest']}" for name, asset in self.assets.items())
            return subprocess.CompletedProcess(args, 0, output + '\n', '')
        if args[:3] == ['gh', 'release', 'upload']:
            for path in map(Path, args[5:]):
                self.assets[path.name] = {'id': 100 + len(self.assets),
                                         'digest': 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()}
        return subprocess.CompletedProcess(args, 0, '{"id": 10}', '')

    def s3_command(self, args, **kwargs):
        self.assertEqual(args[:5], ['aws', '--endpoint-url', 'https://s3.test-region.example.test', '--region', 'test-region'])
        args = args[5:]
        self.commands.append(args)
        target = 's3://bucket/lunaos-repo/'
        if args[:2] == ['s3api', 'list-objects-v2']:
            self.assertEqual(args[2:], ['--bucket', 'bucket', '--prefix', 'lunaos-repo/', '--delimiter', '/', '--output', 'json'])
            contents = [{'Key': 'lunaos-repo/' + name} for name in self.remote] or None
            return subprocess.CompletedProcess(args, 0, json.dumps({'Contents': contents}))
        if args[:2] == ['s3', 'rm']:
            self.remote.pop(args[2].removeprefix(target))
        elif args[2].startswith(target):
            Path(args[3]).write_bytes(self.remote[args[2].removeprefix(target)])
        else:
            self.remote[args[3].removeprefix(target)] = Path(args[2]).read_bytes()
        return subprocess.CompletedProcess(args, 0)

    def test_release_keeps_unchanged_assets_and_removes_orphans_after_metadata_upload(self):
        self.assets[self.repo + '.db']['digest'] = 'sha256:' + '0' * 64
        self.assets['orphan.pkg.tar.zst.sig'] = {'id': 999, 'digest': 'sha256:' + '1' * 64}
        with patch.dict(os.environ, self.env), patch.object(publisher.subprocess, 'run', side_effect=self.release_command):
            publisher.publish_release(self.root, self.repo, self.hashes, self.metadata)
        uploads = [args for args in self.commands if args[:3] == ['gh', 'release', 'upload']]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(uploads[0][5:], [str(self.root / (self.repo + '.db'))])
        deletion = next(index for index, args in enumerate(self.commands) if 'DELETE' in args)
        self.assertGreater(deletion, self.commands.index(uploads[0]))

    def test_release_upload_failure_blocks_metadata_and_deletion(self):
        self.assets[self.package]['digest'] = 'sha256:' + '0' * 64
        self.assets[self.repo + '.db']['digest'] = 'sha256:' + '0' * 64
        def command(args, **kwargs):
            if args[:3] == ['gh', 'release', 'upload']:
                self.commands.append(args)
                raise subprocess.CalledProcessError(1, args)
            return self.release_command(args, **kwargs)
        with patch.dict(os.environ, self.env), patch.object(publisher.subprocess, 'run', side_effect=command):
            with self.assertRaises(subprocess.CalledProcessError):
                publisher.publish_release(self.root, self.repo, self.hashes, self.metadata)
        uploads = [args for args in self.commands if args[:3] == ['gh', 'release', 'upload']]
        self.assertEqual(uploads[0][5:], [str(self.root / self.package)])
        self.assertFalse(any('DELETE' in args for args in self.commands))

    def test_release_digest_mismatch_blocks_metadata_publication(self):
        self.assets[self.package]['digest'] = 'sha256:' + '0' * 64
        self.assets[self.repo + '.db']['digest'] = 'sha256:' + '0' * 64
        def command(args, **kwargs):
            if args[:3] == ['gh', 'release', 'upload']:
                self.commands.append(args)
                return subprocess.CompletedProcess(args, 0)
            return self.release_command(args, **kwargs)
        with patch.dict(os.environ, self.env), patch.object(publisher.subprocess, 'run', side_effect=command):
            with self.assertRaisesRegex(RuntimeError, 'verification failed'):
                publisher.publish_release(self.root, self.repo, self.hashes, self.metadata)
        self.assertEqual(sum(args[:3] == ['gh', 'release', 'upload'] for args in self.commands), 1)

    def test_release_asset_deletion_retains_bounded_retries(self):
        with (patch.object(publisher.subprocess, 'run', side_effect=[subprocess.CalledProcessError(1, ['gh']),
                                                                  subprocess.CompletedProcess(['gh'], 0)]) as command,
              patch.object(publisher.time, 'sleep') as sleep):
            publisher.delete_release_asset('Lenuma-inc/lunaos-repo', 999)
        self.assertEqual(command.call_count, 2)
        sleep.assert_called_once_with(1)

    def s3_uploads(self):
        return [Path(args[2]).name for args in self.commands
                if args[:2] == ['s3', 'cp'] and not args[2].startswith('s3://')]

    def test_s3_keeps_unchanged_files_and_uploads_catalog_after_cleanup(self):
        self.remote['orphan.pkg.tar.zst.sig'] = b'old'
        with patch.dict(os.environ, self.env), patch.object(publisher.subprocess, 'run', side_effect=self.s3_command):
            publisher.publish_s3(self.root, self.repo, self.hashes, self.metadata)
        self.assertEqual(self.s3_uploads(), [self.catalog])
        self.assertNotIn('orphan.pkg.tar.zst.sig', self.remote)
        self.assertEqual(self.commands[-2][:2], ['s3', 'rm'])
        self.assertTrue(self.commands[-1][3].endswith('/' + self.catalog))
        self.assertEqual(json.loads(self.remote[self.catalog]), self.hashes)

    def test_s3_missing_files_and_same_size_changes_are_uploaded_before_metadata(self):
        self.remote.pop(self.package)
        old = dict(self.hashes)
        old[self.package + '.sig'] = '0' * 64
        old[self.repo + '.db'] = '1' * 64
        self.remote[self.catalog] = json.dumps(old).encode()
        with patch.dict(os.environ, self.env), patch.object(publisher.subprocess, 'run', side_effect=self.s3_command):
            publisher.publish_s3(self.root, self.repo, self.hashes, self.metadata)
        uploads = self.s3_uploads()
        self.assertCountEqual(uploads[:2], [self.package, self.package + '.sig'])
        self.assertEqual(uploads[2:], [self.repo + '.db', self.catalog])
        self.assertEqual(self.remote[self.package], (self.root / self.package).read_bytes())

    def test_s3_incomplete_upload_does_not_publish_metadata_or_catalog(self):
        self.remote.pop(self.package)
        def command(args, **kwargs):
            if args[5:7] == ['s3', 'cp'] and Path(args[7]).name == self.package:
                self.commands.append(args[5:])
                return subprocess.CompletedProcess(args, 0)
            return self.s3_command(args, **kwargs)
        with patch.dict(os.environ, self.env), patch.object(publisher.subprocess, 'run', side_effect=command):
            with self.assertRaisesRegex(RuntimeError, 'S3 verification failed'):
                publisher.publish_s3(self.root, self.repo, self.hashes, self.metadata)
        self.assertEqual(self.s3_uploads(), [self.package])

    def test_s3_first_upload_without_catalog_transfers_all_payloads(self):
        self.remote.clear()
        log = io.StringIO()
        with (patch.dict(os.environ, self.env), redirect_stdout(log),
              patch.object(publisher.subprocess, 'run', side_effect=self.s3_command)):
            publisher.publish_s3(self.root, self.repo, self.hashes, self.metadata)
        self.assertCountEqual(self.s3_uploads(), [*self.hashes, self.catalog])
        lines = [line for line in log.getvalue().splitlines() if ': uploaded ' in line]
        self.assertEqual(len(lines), len(self.hashes))
        self.assertRegex(lines[0], r'\(1/2, \d+\.\d{2} MiB/s avg, ETA \d+:\d{2}:\d{2}\)$')
        self.assertRegex(lines[1], r'\(2/2, \d+\.\d{2} MiB/s avg, ETA 00:00:00\)$')
        self.assertIn('ETA 00:00:00', lines[-1])

    def test_signing_preserves_valid_signatures_and_repairs_invalid_ones(self):
        binary = self.root / "bin"
        binary.mkdir()
        gpg = binary / "gpg"
        gpg.write_text("""#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[1:]
if '--verify' in args:
    sys.exit(0 if Path(args[-2]).read_text() == 'valid signature' else 1)
Path(args[args.index('--output') + 1]).write_text('new signature')
""")
        gpg.chmod(0o755)
        env = dict(os.environ, PATH=str(binary) + ':' + os.environ['PATH'],
                   PKGDEST=str(self.root), GPG_PASSPHRASE='test-passphrase')
        script = Path(__file__).with_name('sign.sh')
        subprocess.run(['sh', str(script)], env=env, check=True)
        signature = self.root / (self.package + '.sig')
        self.assertEqual(signature.read_text(), 'valid signature')
        signature.write_text('invalid signature')
        subprocess.run(['sh', str(script)], env=env, check=True)
        self.assertEqual(signature.read_text(), 'new signature')

    def test_inventory_rejects_inconsistent_file_database(self):
        with tarfile.open(self.root / (self.repo + '.files'), 'w:gz') as archive:
            content = ('%FILENAME%\nother-1-1-any.pkg.tar.zst\n%SHA256SUM%\n' + '0' * 64).encode()
            entry = tarfile.TarInfo('other-1-1/desc')
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
        with self.assertRaisesRegex(ValueError, 'databases do not match'):
            publisher.repository_files(self.root, self.repo)

    def test_inventory_rejects_missing_mismatched_or_orphaned_package_files(self):
        for scenario in ('missing-signature', 'wrong-hash', 'orphan-signature'):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                for source in self.root.iterdir():
                    (root / source.name).write_bytes(source.read_bytes())
                if scenario == 'missing-signature':
                    (root / (self.package + '.sig')).unlink()
                elif scenario == 'wrong-hash':
                    (root / self.package).write_bytes(b'changed contents')
                else:
                    (root / 'old.pkg.tar.zst.sig').write_text('orphan')
                with self.assertRaises(ValueError):
                    publisher.repository_files(root, self.repo)


if __name__ == '__main__':
    unittest.main()
