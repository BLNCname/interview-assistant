import hashlib

import httpx
import pytest

from interview_assistant.stt import download


def test_legacy_model_is_cache_only_until_user_requests_download(monkeypatch, tmp_path):
    calls = []
    def lookup(name, *, local_files_only):
        calls.append((name, local_files_only))
        if local_files_only:
            raise FileNotFoundError
        for f in ("config.json", "model.bin", "tokenizer.json"):
            (tmp_path / f).touch()
        return str(tmp_path)
    monkeypatch.setattr("faster_whisper.utils.download_model", lookup)
    with pytest.raises(download.ModelUnavailable):
        download.prepare_model("medium", "cpu", download=False)
    assert download.prepare_model("medium", "cpu", download=True) == (str(tmp_path), None)
    assert calls == [("medium", True), ("medium", False)]
    (tmp_path / "tokenizer.json").unlink()
    with pytest.raises(download.ModelUnavailable, match="tokenizer"):
        download.prepare_model(str(tmp_path), "cpu", download=False)
    assert len(calls) == 2


@pytest.mark.parametrize("supports_ranges", [True, False])
def test_interrupted_model_download_resumes_or_restarts(tmp_path, monkeypatch, supports_ranges):
    content = b"valid speech model"
    target = tmp_path / "model.bin"
    partial = target.with_suffix(".bin.part")
    partial.write_bytes(content[:5])
    file = download.ModelFile("model.bin", len(content), hashlib.sha256(content).hexdigest())
    monkeypatch.setattr(download.time, "sleep", lambda _: None)
    monkeypatch.setenv("HF_ENDPOINT", "https://mirror.example")
    hosts = []

    def serve(request):
        hosts.append(request.url.host)
        assert request.headers["range"] == "bytes=5-"
        if len(hosts) == 1:
            return httpx.Response(503)
        if supports_ranges:
            return httpx.Response(206, content=content[5:], headers={
                "Content-Range": f"bytes 5-{len(content)-1}/{len(content)}",
            })
        return httpx.Response(200, content=content)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        download._fetch(client, target, file, "/pinned", lambda _: None)
    assert hosts == ["mirror.example", "huggingface.co"]
    assert target.read_bytes() == content
    assert not partial.exists()


def test_invalid_download_is_never_published(tmp_path, monkeypatch):
    monkeypatch.setattr(download.time, "sleep", lambda _: None)
    file = download.ModelFile("weights", 3, hashlib.sha256(b"yes").hexdigest())
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"bad"))) as client:
        with pytest.raises(download.ModelUnavailable):
            download._fetch(client, tmp_path / "weights", file, "/pinned", lambda _: None)
    assert not (tmp_path / "weights").exists()


@pytest.mark.parametrize("status", [403, 416, 206])
def test_rejected_or_invalid_resume_retries_without_range(tmp_path, monkeypatch, status):
    monkeypatch.setattr(download.time, "sleep", lambda _: None)
    data = b"valid"
    file = download.ModelFile("weights", len(data), hashlib.sha256(data).hexdigest())
    target = tmp_path / "weights"
    partial = target.with_suffix(".part")
    partial.write_bytes(data[:2])
    ranges = []

    def serve(request):
        ranges.append(request.headers.get("range"))
        if len(ranges) == 1:
            return httpx.Response(status, headers={"Content-Range": "bytes 0-4/5"})
        assert partial.read_bytes() == data[:2]
        return httpx.Response(200, content=data)

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        download._fetch(client, target, file, "/pinned", lambda _: None)
    assert ranges == ["bytes=2-", None]
    assert target.read_bytes() == data


def test_verified_local_snapshot_never_needs_network_configuration(tmp_path, monkeypatch):
    file = download.ModelFile("weights", 2, hashlib.sha256(b"ok").hexdigest())
    data = download.Snapshot("test/repo", "a" * 40, (file,))
    root = tmp_path / "stt" / data.revision
    root.mkdir(parents=True)
    (root / file.path).write_bytes(b"ok")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "absent.pem"))
    assert download.prepare_snapshot(data, cache=tmp_path, download=False, progress=lambda _: None) == root


def test_catalog_contains_pinned_weights_and_matching_gpu_encoders():
    for name in download.MODEL_LABELS:
        for part in ("model", "encoder"):
            snapshot = download.snapshot(name, part)
            assert len(snapshot.revision) == 40
            assert all(len(f.sha256) == 64 and f.size > 0 for f in snapshot.files)
            if part == "encoder":
                assert snapshot.repository.endswith("/whisper-" + name)
