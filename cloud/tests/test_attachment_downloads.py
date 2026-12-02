import base64
import hashlib
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import boto3
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))
import attachment_downloads
import service


@mock_aws
class PreparedDownloadTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, AWS_DEFAULT_REGION='us-east-1', BUCKET='fixture-source',
                         ATTACHMENT_CACHE_BUCKET='fixture-cache')
        env.start()
        self.addCleanup(env.stop)
        self.s3 = boto3.client('s3')
        for bucket in ('fixture-cache', 'fixture-source'):
            self.s3.create_bucket(Bucket=bucket)
        self.s3.put_bucket_versioning(Bucket='fixture-source', VersioningConfiguration={'Status': 'Enabled'})
        self.row = {'pk': 'fixture#one', 'sk': 'MSG#fixture', 'key': 'fixture.eml'}

    def put(self, data, name='fixture.bin'):
        message = EmailMessage()
        message.set_content('Generated attachment test')
        message.add_attachment(data, maintype='application', subtype='octet-stream', filename=name)
        raw = message.as_bytes()
        self.s3.put_object(Bucket='fixture-source', Key=self.row['key'], Body=raw)
        return raw

    def get(self, offset, row=None, s3=None, part='2'):
        return service.read_message(s3 or self.s3, row or self.row,
                                    ['messages', 'fixture', 'downloads', part], {'offset': str(offset)})

    def test_ranges_match_original_contract_and_refresh_on_new_version(self):
        data = bytes(range(256)) * 10000
        name = '生成' * 450 + '.bin'
        raw = self.put(data, name)
        with patch.object(service, 'prepare_attachment', wraps=service.prepare_attachment) as prepare:
            offsets = (0, 137, attachment_downloads.CHUNK_SIZE, 2 * attachment_downloads.CHUNK_SIZE, len(data))
            chunks = [self.get(offset) for offset in offsets]
            self.assertEqual(prepare.call_count, 1)
            with self.assertRaisesRegex(ValueError, 'exceeds size'):
                self.get(len(data) + 1)
            self.put(b'', 'empty.bin')
            self.assertEqual(self.get(0), {'name': 'empty.bin', 'size': 0, 'offset': 0, 'next_offset': None,
                                            'data': '', 'sha256': hashlib.sha256(b'').hexdigest()})
            self.assertEqual(prepare.call_count, 2)
        for offset, chunk in zip(offsets, chunks):
            self.assertEqual(chunk, service.attachment_chunk(raw, 2, str(offset)))

    def test_overlapping_readers_publish_one_preparation(self):
        self.put(b'a' * (attachment_downloads.CHUNK_SIZE + 25))
        entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
        original = service.prepare_attachment

        def held(*args):
            entered.set()
            self.assertTrue(release.wait(10))
            return original(*args)

        # A second client stands for another Lambda container with no local state.
        other = boto3.client('s3')
        head = other.head_object

        def observe(**kwargs):
            obj = head(**kwargs)
            if 'lease' in obj['Metadata']:
                waiting.set()
            return obj

        with patch.object(service, 'prepare_attachment', side_effect=held) as prepare, \
             patch.object(other, 'head_object', side_effect=observe), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.get, 0)
            try:
                self.assertTrue(entered.wait(10))
                following = pool.submit(self.get, attachment_downloads.CHUNK_SIZE, s3=other)
                self.assertTrue(waiting.wait(10))
            finally:
                release.set()
            self.assertEqual(first.result()['next_offset'], attachment_downloads.CHUNK_SIZE)
            self.assertEqual(base64.b64decode(following.result()['data']), b'a' * 25)
            self.assertEqual(prepare.call_count, 1)

    def test_failed_prepare_releases_claim_and_quarantine_precedes_lookup(self):
        self.put(b'fixture')
        with self.assertRaises(service.Denied):
            self.get(0, part='4')
        self.assertEqual(self.s3.list_objects_v2(Bucket='fixture-cache')['KeyCount'], 0)
        with patch.object(service, 'prepare_attachment', side_effect=OSError('fixture failure')):
            with self.assertRaises(OSError):
                self.get(0)
        self.assertEqual(self.get(0)['name'], 'fixture.bin')
        with patch.object(self.s3, 'head_object', side_effect=AssertionError('touched cache or source')):
            with self.assertRaises(service.Denied):
                self.get(0, row={**self.row, 'quarantined': True})
            with self.assertRaisesRegex(ValueError, 'Invalid attachment offset'):
                self.get('-1')

    def test_abandoned_claim_is_replaced_and_old_owner_cannot_delete_result(self):
        self.put(b'fixture')
        self.get(0)
        [obj] = self.s3.list_objects_v2(Bucket='fixture-cache')['Contents']
        cached = {'Bucket':'fixture-cache', 'Key':obj['Key']}
        lease = self.s3.put_object(**cached, Body=b'abandoned', Metadata={'lease':'1'})
        head = self.s3.head_object

        def stale(**kwargs):
            result = head(**kwargs)
            if 'lease' in result['Metadata']:
                result['LastModified'] -= timedelta(minutes=1)
            return result

        with patch.object(self.s3, 'head_object', side_effect=stale):
            self.assertEqual(base64.b64decode(self.get(0)['data']), b'fixture')
        from botocore.exceptions import ClientError
        with self.assertRaises(ClientError) as old_producer:
            self.s3.delete_object(**cached, IfMatch=lease['ETag'])
        self.assertEqual(attachment_downloads.status(old_producer.exception), 412)

    def test_source_replaced_during_preparation_never_publishes_old_cache_key(self):
        self.put(b'before')
        get = self.s3.get_object

        def replace_source(**kwargs):
            self.put(b'after')
            return get(**kwargs)

        with patch.object(self.s3, 'get_object', side_effect=replace_source):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.get(0)
        self.assertEqual(self.s3.list_objects_v2(Bucket='fixture-cache')['KeyCount'], 0)
        self.assertEqual(base64.b64decode(self.get(0)['data']), b'after')
