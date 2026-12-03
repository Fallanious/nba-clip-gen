"""Replace AV1 game objects with verified H.264 MP4s. Default: read-only inventory."""
import argparse
import base64
from contextlib import closing
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlencode

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

from prepare_download import SIZE_TOLERANCE, TARGET_BYTES, probe, video_budget

GAME_KEY = re.compile(r'games/[0-9]{9}[A-Z]{3}\.(?:mp4|mkv|webm)')
AAC_RATE = 96000


def video(info):
    return next(s for s in info['streams'] if s['codec_type'] == 'video')


def audio(info):
    return [s for s in info['streams'] if s['codec_type'] == 'audio']


def encode(source, dest, info):
    tracks = audio(info)
    # Budget the bitrate of the *output* audio. MKV and Opus often lack bitrate metadata.
    audio_args = []
    output_tracks = []
    for index, track in enumerate(tracks):
        copy = track['codec_name'] == 'aac' and str(track.get('bit_rate', '')).isdigit() and int(track['bit_rate']) > 0
        rate = int(track['bit_rate']) if copy else AAC_RATE
        output_tracks.append({'codec_type': 'audio', 'bit_rate': rate})
        audio_args.extend([f'-c:a:{index}', 'copy' if copy else 'aac'])
        if not copy:
            audio_args.extend([f'-b:a:{index}', str(rate)])

    bitrate = min(8_000_000, video_budget({'format': info['format'], 'streams': output_tracks}))
    for _ in range(2):
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', str(source),
                        '-map', '0:v:0', '-map', '0:a?', '-c:v', 'libx264', '-preset', 'medium',
                        '-threads:v', '4', '-pix_fmt', 'yuv420p', '-b:v', str(bitrate),
                        *audio_args, '-movflags', '+faststart', str(dest)], check=True, timeout=7200)
        size = dest.stat().st_size
        if 0 < size <= TARGET_BYTES * SIZE_TOLERANCE:
            break
        bitrate = int(bitrate * TARGET_BYTES / max(size, 1) * 0.98)
    else:
        raise ValueError('Encoded file exceeds size target.')

    result = probe(str(dest))
    v, original = video(result), video(info)
    if (v['codec_name'] != 'h264' or v['pix_fmt'] != 'yuv420p'
            or (v['width'], v['height']) != (original['width'], original['height'])
            or abs(float(Fraction(v['avg_frame_rate']) / Fraction(original['avg_frame_rate'])) - 1) > 0.01
            or abs(float(result['format']['duration']) - float(info['format']['duration'])) > 1
            or [a['codec_name'] for a in audio(result)] != ['aac'] * len(tracks)):
        raise ValueError('Encoded stream validation failed.')
    subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-i', str(dest), '-map', '0:v:0',
                    '-map', '0:a?', '-f', 'null', '-'], check=True, timeout=7200)


def migrate(s3, bucket, key, apply, backup_dir):
    obj = {'Bucket': bucket, 'Key': key}
    head = s3.head_object(**obj)
    url = s3.generate_presigned_url('get_object', Params=obj, ExpiresIn=180)
    # Never include the signed URL or ffprobe stderr in a diagnostic.
    inspected = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                '-show_entries', 'stream=codec_name', '-of', 'json', url],
                               capture_output=True, timeout=60)
    if inspected.returncode:
        raise ValueError('Cannot probe S3 game.')
    codec = json.loads(inspected.stdout)['streams'][0]['codec_name']
    if codec != 'av1':
        return f'skip ({codec})'
    if not apply:
        return 'would replace (av1)'
    with tempfile.TemporaryDirectory(prefix='game-codec-') as temp:
        source, dest = Path(temp) / 'source', Path(temp) / 'encoded.mp4'
        response = s3.get_object(**obj, IfMatch=head['ETag'])
        with closing(response['Body']) as body, source.open('wb') as file:
            shutil.copyfileobj(body, file, 1024 * 1024)
        info = probe(str(source))
        if video(info)['codec_name'] != 'av1' or source.stat().st_size != head['ContentLength']:
            raise ValueError('Source changed or download incomplete.')
        encode(source, dest, info)
        if backup_dir:
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / (head['ETag'].strip('"') + '-' + Path(key).name)
            # Rename only a complete backup, including on a retry after interruption.
            with tempfile.NamedTemporaryFile(dir=backup_dir, delete=False) as pending:
                try:
                    with source.open('rb') as file:
                        shutil.copyfileobj(file, pending)
                    pending.flush()
                    os.fsync(pending.fileno())
                    os.replace(pending.name, backup)
                finally:
                    Path(pending.name).unlink(missing_ok=True)

        digest = hashlib.sha256()
        with dest.open('rb') as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b''):
                digest.update(chunk)
            checksum = base64.b64encode(digest.digest()).decode()
            file.seek(0)
            attrs = {k: head[k] for k in ('Metadata', 'CacheControl', 'ContentDisposition',
                     'ContentLanguage', 'StorageClass', 'ServerSideEncryption', 'SSEKMSKeyId',
                     'BucketKeyEnabled') if k in head}
            tags = s3.get_object_tagging(**obj)['TagSet']
            if tags:
                attrs['Tagging'] = urlencode([(t['Key'], t['Value']) for t in tags])
            # S3 validates the checksum and compares the current source ETag atomically.
            s3.put_object(**obj, Body=file, ContentType='video/mp4', IfMatch=head['ETag'],
                          ChecksumSHA256=checksum, **attrs)
        stored = s3.head_object(**obj, ChecksumMode='ENABLED')
        if stored.get('ChecksumSHA256') != checksum or stored['ContentLength'] != dest.stat().st_size:
            raise ValueError('Post-upload checksum or length mismatch.')
        return f'replaced ({dest.stat().st_size / 1e6:.1f} MB)'


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bucket', default=os.getenv('S3_BUCKET'), help='defaults to S3_BUCKET')
    parser.add_argument('--key', help='limit to one exact games/<bbref_id>.<ext> key')
    parser.add_argument('--apply', action='store_true', help='replace objects in place')
    parser.add_argument('--backup-dir', type=Path, help='keep the original files in this local directory')
    args = parser.parse_args()
    if not args.bucket or (args.key and not GAME_KEY.fullmatch(args.key)):
        parser.error('Supply a bucket and a valid game key.')
    s3 = boto3.client('s3', region_name=os.getenv('AWS_REGION') or os.getenv('AWS_DEFAULT_REGION') or 'us-east-2')
    if args.key:
        keys = [args.key]
    else:
        pages = s3.get_paginator('list_objects_v2').paginate(Bucket=args.bucket, Prefix='games/')
        keys = [obj['Key'] for page in pages for obj in page.get('Contents', []) if GAME_KEY.fullmatch(obj['Key'])]
    failed = 0
    for index, key in enumerate(keys, 1):
        print(f'[{index}/{len(keys)}] {key}', flush=True)
        try:
            print(' ', migrate(s3, args.bucket, key, args.apply, args.backup_dir), flush=True)
        except (OSError, ValueError, KeyError, IndexError, ArithmeticError, subprocess.SubprocessError, ClientError) as exc:
            # Subprocess exceptions can contain a signed URL in their argv.
            detail = type(exc).__name__ if isinstance(exc, subprocess.SubprocessError) else str(exc)
            print(f'  failed: {detail}', file=sys.stderr, flush=True)
            failed += 1
    return int(bool(failed))


if __name__ == '__main__':
    sys.exit(main())
