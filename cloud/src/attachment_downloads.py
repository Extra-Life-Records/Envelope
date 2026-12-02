"""Private, expiring prepared attachment ranges shared by Lambda instances."""
import base64
import hashlib
import json
import time
import uuid
from contextlib import closing

from botocore.exceptions import ClientError


CHUNK_SIZE = 1024 * 1024
LEASE_SECONDS = 30  # A producer cannot outlive its Lambda invocation.


def status(exc):
    return exc.response['ResponseMetadata']['HTTPStatusCode']


def response(name, size, digest, offset, chunk):
    following = offset + len(chunk)
    return {'name': name, 'data': base64.b64encode(chunk).decode(), 'size': size,
            'offset': offset, 'sha256': digest, 'next_offset': following if following < size else None}


def bounds(offset, size):
    if offset > size:
        raise ValueError('Attachment offset exceeds size')
    return min(size - offset, CHUNK_SIZE)


def read_range(s3, obj, etag, start, length):
    if not length:
        return b''
    result = s3.get_object(**obj, IfMatch=etag, Range=f'bytes={start}-{start + length - 1}')
    with closing(result['Body']) as stream:
        data = stream.read()
    if len(data) != length:
        raise OSError('Incomplete attachment range')
    return data


def cached_chunk(s3, obj, head, offset):
    # The filename lives inside the encrypted object body. MIME names can exceed
    # S3's 2 KiB metadata limit; only numeric sizes and the digest are metadata.
    name_len = int(head['Metadata']['namebytes'])
    size = head['ContentLength'] - name_len
    length = bounds(offset, size)
    if offset == 0:
        first = read_range(s3, obj, head['ETag'], 0, name_len + length)
        name, chunk = first[:name_len], first[name_len:]
    else:
        name = read_range(s3, obj, head['ETag'], 0, name_len)
        chunk = read_range(s3, obj, head['ETag'], name_len + offset, length)
    return response(name.decode(), size, head['Metadata']['sha256'], offset, chunk)


def download(s3, cache_bucket, source_bucket, row, part, offset, max_raw, prepare):
    raw_object = {'Bucket': source_bucket, 'Key': row['key']}
    source = s3.head_object(**raw_object)
    if source['ContentLength'] > max_raw:
        raise ValueError('Message exceeds size limit')
    # Include the mailbox generation and both object validators. Older rows
    # need no migration, and replacing an S3 object never reuses old ranges.
    identity = [row['pk'], row['sk'], source_bucket, row['key'], source.get('VersionId'), source['ETag'], part]
    key = 'v1/' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    obj = {'Bucket': cache_bucket, 'Key': key}
    deadline = time.monotonic() + LEASE_SECONDS - 3
    while time.monotonic() < deadline:
        try:
            head = s3.head_object(**obj)
        except ClientError as exc:
            if status(exc) != 404:
                raise
            condition = {'IfNoneMatch': '*'}
        else:
            if 'lease' not in head['Metadata']:
                return cached_chunk(s3, obj, head, offset)
            if time.time() - head['LastModified'].timestamp() < LEASE_SECONDS:
                time.sleep(0.15)
                continue
            condition = {'IfMatch': head['ETag']}
        # Each lease has a different ETag, including after a crashed producer.
        try:
            lease = s3.put_object(**obj, **condition, Body=uuid.uuid4().bytes, Metadata={'lease': '1'})['ETag']
        except ClientError as exc:
            if status(exc) not in (409, 412):
                raise
            continue
        try:
            try:
                raw = s3.get_object(**raw_object, IfMatch=source['ETag'])
            except ClientError as exc:
                if status(exc) in (404, 412):
                    raise ValueError('Message changed during download') from exc
                raise
            with closing(raw['Body']) as stream:
                if raw.get('VersionId') != source.get('VersionId'):
                    raise ValueError('Message changed during download')
                body = stream.read(max_raw + 1)
            if len(body) != source['ContentLength']:
                raise ValueError('Message changed during download')
            name, payload, digest = prepare(body, part)
            name_bytes = name.encode()
            s3.put_object(**obj, IfMatch=lease, Body=name_bytes + payload,
                          Metadata={'namebytes': str(len(name_bytes)), 'sha256': digest})
        except Exception:
            try:
                s3.delete_object(**obj, IfMatch=lease)
            except ClientError as exc:
                if status(exc) not in (404, 409, 412):
                    raise
            raise
        length = bounds(offset, len(payload))
        return response(name, len(payload), digest, offset, payload[offset:offset + length])
    raise TimeoutError('Attachment preparation is busy')
