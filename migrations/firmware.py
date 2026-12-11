"""Import the legacy catalog and add published Echo and Tango firmware builds."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen

from app.services.firmware_catalog import CREATE_CATALOG, FIRMWARE_FILES, insert_entries
from app.utils.sqlite_utils import connect_sqlite


logger = logging.getLogger(__name__)
_VERSION = r'[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?'
_RELEASE_TAG = re.compile(
    rf'(echo|tango)[_-]v?{_VERSION}|v?{_VERSION}[_-](echo|tango)|(?:latest|beta)-(echo|tango)',
    re.IGNORECASE,
)


class FirmwareSourceError(OSError):
    """A GitHub request failed or its firmware data could not be validated."""


def _reserve_tag_id(tag, folder, registered):
    firmware_id = tag
    if firmware_id in registered:
        # GitHub can repoint a tag. Keep each existing download ID bound to its bytes.
        base_id = f'{tag}@{sha256(folder.encode()).hexdigest()}'
        firmware_id = base_id
        suffix = 1
        while firmware_id in registered:
            firmware_id = f'{base_id}.{suffix}'
            suffix += 1
    registered[firmware_id] = folder
    return firmware_id


def initialize_firmware_catalog(database, data_root):
    """Import the old manifest once, in the same transaction as table creation."""
    firmware_root = data_root / 'firmware'
    with closing(connect_sqlite(database)) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'firmware_catalog' AND type = 'table'").fetchone():
            columns = {row[1] for row in connection.execute('PRAGMA table_info(firmware_catalog)')}
            return

        entries = {}
        for path in (data_root / 'db' / 'firmware_metadata.json', firmware_root / 'firmware.json'):
            if not path.is_file():
                continue
            manifest = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(manifest, dict) or not all(isinstance(entry, dict) for entry in manifest.values()):
                raise ValueError(f'Invalid firmware catalog at {path}')
            entries.update(manifest)

        if all((firmware_root / 'default' / asset).is_file() for asset in FIRMWARE_FILES):
            entries.setdefault('default', {
                'name': 'Default Firmware', 'version': '1.0.0', 'folder': 'default',
                'description': 'Default firmware included with the release',
                'created_at': datetime.now(timezone.utc).isoformat(),
            })

        connection.execute(CREATE_CATALOG)
        insert_entries(connection, entries)


def _github_chunks(url):
    size = 0
    try:
        with urlopen(url, timeout=30) as response:
            expected_size = getattr(response, 'length', None)
            while chunk := response.read(64 * 1024):
                size += len(chunk)
                yield chunk
    except (OSError, HTTPException) as exc:
        raise FirmwareSourceError(f'Could not download {url}: {exc}') from exc
    if not size or (expected_size is not None and size != expected_size):
        raise FirmwareSourceError(f'Empty or incomplete response from {url}')


def _download(url, destination):
    for attempt in range(3):
        try:
            with destination.open('wb') as output:
                for chunk in _github_chunks(url):
                    output.write(chunk)
            return
        except FirmwareSourceError:
            if attempt == 2:
                raise


def _published_firmware(api_url, repository):
    candidates = []
    page = 1
    while True:
        url = f'{api_url}/repos/{repository}/releases?per_page=100&page={page}'
        try:
            releases = json.loads(b''.join(_github_chunks(url)))
        except ValueError as exc:
            raise FirmwareSourceError('Invalid GitHub firmware release listing') from exc
        if not isinstance(releases, list):
            raise FirmwareSourceError('Invalid GitHub firmware release listing')

        for release in releases:
            tag = release['tag_name']
            match = _RELEASE_TAG.fullmatch(tag)
            if release.get('draft') or not match:
                continue
            device = next(group.lower() for group in match.groups() if group)
            assets = {asset['name']: asset.get('digest') for asset in release['assets']
                      if asset['name'] in FIRMWARE_FILES}
            if 'firmware.bin' in assets:
                candidates.append((tag, release.get('name') or tag, device, assets))

        if len(releases) < 100:
            break
        page += 1

    if not candidates:
        raise FirmwareSourceError('No published Echo or Tango firmware releases found')
    return sorted(candidates, key=lambda candidate: candidate[0].lower().startswith(('latest-', 'beta-')))


def _asset_hashes(directory, filenames):
    return {name: sha256((directory / name).read_bytes()).digest() for name in filenames}


def _bundle_folder(device, hashes):
    # Keep the hash of a complete bundle identical to the original storage format.
    digest = sha256(b''.join(hashes.get(name, bytes(32)) for name in FIRMWARE_FILES)).hexdigest()
    return f'.releases/{device}-{digest}'


def sync_latest_firmware(database, data_root):
    """Download published builds and return the number of new catalog entries."""
    initialize_firmware_catalog(database, data_root)
    github = (os.environ.get('GITHUB_WEB_URL') or 'https://github.com').rstrip('/')
    default_api = 'https://api.github.com' if github == 'https://github.com' else f'{github}/api/v3'
    api_url = (os.environ.get('GITHUB_API_URL') or default_api).rstrip('/')
    owner = os.environ.get('GITHUB_OWNER') or 'Boondock-Echo'
    repository = os.environ.get('GITHUB_FIRMWARE_REPO') or 'Echo-Tango'
    repository_path = f'{quote(owner, safe="")}/{quote(repository, safe="")}'
    release_url = f'{github}/{repository_path}/releases/download'
    candidates = _published_firmware(api_url, repository_path)
    firmware_root = data_root / 'firmware'
    releases = firmware_root / '.releases'
    releases.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix='.download-', dir=releases) as temporary:
        staging = Path(temporary)
        bundles = {}
        for index, (tag, release_name, device, assets) in enumerate(candidates):
            expected = {name: bytes.fromhex(digest[7:]) for name, digest in assets.items()
                        if digest and re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest)}
            folder = None
            if len(expected) == len(assets):
                folder = _bundle_folder(device, expected)
                if folder in bundles:
                    continue

            bundle = firmware_root / folder if folder else None
            if (bundle is None or not all((bundle / asset).is_file() for asset in assets)
                    or _asset_hashes(bundle, assets) != expected):
                bundle = staging / str(index)
                bundle.mkdir()
                for asset in assets:
                    _download(f'{release_url}/{quote(tag, safe="")}/{asset}', bundle / asset)
                hashes = _asset_hashes(bundle, assets)
                if any(hashes[name] != digest for name, digest in expected.items()):
                    raise FirmwareSourceError(f'GitHub firmware checksum mismatch for {tag}')
                folder = _bundle_folder(device, hashes)
                if folder in bundles:
                    continue

            pattern = rf'{device.upper()}-v({_VERSION})'.encode('ascii')
            versions = set(re.findall(pattern, (bundle / 'firmware.bin').read_bytes()))
            if len(versions) != 1:
                raise FirmwareSourceError(f'Expected one embedded firmware version in {tag}, found {len(versions)}')
            version = versions.pop().decode('ascii')
            bundles[folder] = tag, bundle, {
                'name': release_name, 'device_type': device, 'version': version,
                'folder': folder,
                'created_at': datetime.now(timezone.utc).isoformat(),
            }

        # Publish only after all downloads validate. Match existing rows by bundle
        # to keep their metadata and binaries when replacing a generated ID.
        with closing(connect_sqlite(database)) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            registered = dict(connection.execute('SELECT id, folder FROM firmware_catalog'))
            ids_by_folder = {folder: firmware_id for firmware_id, folder in registered.items()}
            entries = {}
            for folder, (tag, bundle, info) in bundles.items():
                destination = firmware_root / folder
                if bundle != destination:
                    if destination.exists():
                        for asset in bundle.iterdir():
                            asset.replace(destination / asset.name)
                    else:
                        bundle.rename(destination)
                old_id = ids_by_folder.get(folder)
                if old_id is None:
                    entries[_reserve_tag_id(tag, folder, registered)] = info
                    continue
                old_tag = old_id.split('@', 1)[0]
                if not _RELEASE_TAG.fullmatch(old_tag):
                    new_id = _reserve_tag_id(tag, folder, registered)
                    connection.execute('UPDATE firmware_catalog SET id = ?, name = ? WHERE id = ?',
                                       (new_id, info['name'], old_id))
                    del registered[old_id]
                elif old_tag == tag:
                    connection.execute('UPDATE firmware_catalog SET name = ? WHERE id = ? AND name != ?',
                                       (info['name'], old_id, info['name']))
            added_count = insert_entries(connection, entries)

    for info in entries.values():
        logger.info('Registered GitHub firmware for %s (%s)', info['device_type'], info['version'])
    return added_count
