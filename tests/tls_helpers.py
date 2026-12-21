"""A throw-away certificate authority for the tests of the per-block ``ca_bundle`` setting.

``make_ca(folder)`` writes ``ca.crt`` (the CA certificate, PEM) and ``certs/public.crt`` + ``certs/private.key`` (a
server certificate for ``localhost`` and ``127.0.0.1`` signed by that CA, the layout ``minio --certs-dir`` reads).
Needs the ``cryptography`` package (in docker/requirements-app.lock); callers ``pytest.importorskip`` it.
"""
from __future__ import annotations

import datetime
import ipaddress
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ScratchCA:
    ca_cert: Path
    certs_dir: Path


def make_ca(folder: Path, common_name: str = 'anthive test ca') -> ScratchCA:
    """A CA valid for one day and a server certificate it signed (EC P-256, SHA-256)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    start, end = now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=1)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    ca_cert = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
               .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
               .not_valid_before(start).not_valid_after(end)
               .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
               .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                            content_commitment=False, key_encipherment=False,
                                            data_encipherment=False, key_agreement=False, encipher_only=False,
                                            decipher_only=False), critical=True)
               .sign(ca_key, hashes.SHA256()))
    server_key = ec.generate_private_key(ec.SECP256R1())
    server_cert = (x509.CertificateBuilder()
                   .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')]))
                   .issuer_name(ca_name).public_key(server_key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(start).not_valid_after(end)
                   .add_extension(x509.SubjectAlternativeName([
                       x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),
                       critical=False)
                   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                   .sign(ca_key, hashes.SHA256()))
    certs_dir = folder / 'certs'
    certs_dir.mkdir(exist_ok=True)
    (certs_dir / 'public.crt').write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    (certs_dir / 'private.key').write_bytes(server_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (folder / 'ca.crt').write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    return ScratchCA(ca_cert=folder / 'ca.crt', certs_dir=certs_dir)
