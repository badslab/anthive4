"""
File checksum utilities for anthive
"""

import hashlib
from pathlib import Path


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """Hex SHA256 of a file, read in chunks; the one definition (GitLab #95).

    Used by the ingest pipeline, the watcher's artefact publisher and h5ad merge, ant-sync, ant-ingest
    and the library index.

    Args:
        path: File to hash.
        chunk_size: Bytes read at a time (1 MiB); the digest does not depend on it.

    Returns:
        Lower-case hexadecimal SHA256 digest.

    Raises:
        OSError: The file cannot be opened or read.
    """
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b''):
            digest.update(chunk)
    return digest.hexdigest()


def calculate_sha256(file_path: Path, chunk_size: int = 8192) -> str:
    """Older name of ``sha256_file`` (same digest), kept for its callers."""
    return sha256_file(file_path, chunk_size)


def verify_checksum(file_path: Path, expected_checksum: str) -> bool:
    """
    Verify file matches expected checksum

    Args:
        file_path: Path to file to verify
        expected_checksum: Expected SHA256 checksum (hex string)

    Returns:
        True if checksums match, False otherwise
    """
    actual_checksum = calculate_sha256(file_path)
    return actual_checksum.lower() == expected_checksum.lower()


def format_checksum(checksum: str, short: bool = False) -> str:
    """
    Format checksum for display

    Args:
        checksum: SHA256 checksum hex string
        short: If True, return abbreviated version (first 8 chars)

    Returns:
        Formatted checksum string
    """
    if short:
        return checksum[:8]
    return checksum
