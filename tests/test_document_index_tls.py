"""Elasticsearch CA 설정이 실제 TLS 연결에서 검증되는지 확인한다."""

import json
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app.platform.document_index import DocumentIndex


@pytest.fixture(scope="module")
def tls_certificates(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, Path, Path]:
    directory = tmp_path_factory.mktemp("elasticsearch-tls")
    now = datetime.now(UTC).replace(tzinfo=None)

    def issue_ca(common_name: str) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=None,
                    decipher_only=None,
                ),
                True,
            )
            .sign(key, hashes.SHA256())
        )
        return key, certificate

    ca_key, ca_certificate = issue_ca("test Elasticsearch CA")
    _, other_ca_certificate = issue_ca("untrusted test CA")
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    server_certificate = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_certificate.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), False
        )
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = directory / "ca.crt"
    other_ca_path = directory / "other-ca.crt"
    certificate_path = directory / "server.crt"
    key_path = directory / "server.key"
    ca_path.write_bytes(ca_certificate.public_bytes(serialization.Encoding.PEM))
    other_ca_path.write_bytes(
        other_ca_certificate.public_bytes(serialization.Encoding.PEM)
    )
    certificate_path.write_bytes(
        server_certificate.public_bytes(serialization.Encoding.PEM)
    )
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, other_ca_path, certificate_path, key_path


class _ElasticsearchHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = json.dumps(
            {
                "name": "test-node",
                "cluster_name": "test-cluster",
                "cluster_uuid": "test-cluster-uuid",
                "version": {
                    "number": "9.5.1",
                    "build_flavor": "default",
                    "build_type": "test",
                    "build_hash": "test",
                    "build_date": "2026-12-14T00:00:00Z",
                    "build_snapshot": False,
                    "lucene_version": "10.2.2",
                    "minimum_wire_compatibility_version": "8.0.0",
                    "minimum_index_compatibility_version": "8.0.0",
                },
                "tagline": "You Know, for Search",
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Elastic-Product", "Elasticsearch")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *args: object) -> None:
        return


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    def handle_error(self, _request: object, _client_address: tuple[str, int]) -> None:
        return


@contextmanager
def _serve_elasticsearch(
    certificate_path: Path | None = None,
    key_path: Path | None = None,
) -> Iterator[tuple[str, int]]:
    server = _QuietThreadingHTTPServer(("127.0.0.1", 0), _ElasticsearchHandler)
    server.daemon_threads = True
    if certificate_path and key_path:
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain(certificate_path, key_path)
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)
    address, port = server.server_address
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield address, port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def elasticsearch_server() -> Iterator[str]:
    with _serve_elasticsearch() as (address, port):
        yield f"http://{address}:{port}"


@pytest.fixture
def https_elasticsearch_server(tls_certificates) -> Iterator[tuple[str, str]]:
    _, _, certificate_path, key_path = tls_certificates
    with _serve_elasticsearch(certificate_path, key_path) as (_, port):
        yield f"https://localhost:{port}", f"https://127.0.0.1:{port}"


def test_http_로컬_elasticsearch는_ca_미설정으로_연결한다(elasticsearch_server):
    index = DocumentIndex(elasticsearch_server)
    try:
        assert index.client.info()["cluster_name"] == "test-cluster"
    finally:
        index.client.close()


def test_https_elasticsearch는_신뢰한_ca와_호스트명이_일치하면_연결한다(
    https_elasticsearch_server, tls_certificates
):
    valid_url, _ = https_elasticsearch_server
    ca_path, _, _, _ = tls_certificates
    index = DocumentIndex(valid_url, ca_certs=str(ca_path))
    try:
        assert index.client.info()["cluster_name"] == "test-cluster"
    finally:
        index.client.close()


def test_https_elasticsearch는_신뢰하지_않는_ca를_거부한다(
    https_elasticsearch_server, tls_certificates
):
    valid_url, _ = https_elasticsearch_server
    _, other_ca_path, _, _ = tls_certificates
    index = DocumentIndex(valid_url, ca_certs=str(other_ca_path))
    try:
        with pytest.raises(Exception):
            index.client.info()
    finally:
        index.client.close()


def test_https_elasticsearch는_호스트명이_일치하지_않으면_거부한다(
    https_elasticsearch_server, tls_certificates
):
    _, wrong_host_url = https_elasticsearch_server
    ca_path, _, _, _ = tls_certificates
    index = DocumentIndex(wrong_host_url, ca_certs=str(ca_path))
    try:
        with pytest.raises(Exception):
            index.client.info()
    finally:
        index.client.close()


def test_https_elasticsearch는_존재하지_않는_ca_파일을_사용하지_못한다(
    https_elasticsearch_server, tmp_path
):
    valid_url, _ = https_elasticsearch_server
    with pytest.raises(Exception):
        index = DocumentIndex(valid_url, ca_certs=str(tmp_path / "missing-ca.crt"))
        try:
            index.client.info()
        finally:
            index.client.close()
