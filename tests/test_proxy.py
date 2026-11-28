import base64
import io
import os

import pytest
from PIL import Image

from fake_pollinations import FakeServer
from pollinations_proxy.backend import PollinationsBackend
from pollinations_proxy.config import Config
from pollinations_proxy.server import create_app


def make_png(color=(200, 30, 30), size=(32, 24)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture()
def fake():
    fs = FakeServer(expected_key="test-key").start()
    yield fs
    fs.stop()


@pytest.fixture()
def client(fake, tmp_path):
    cfg = Config(api_key="test-key", api_base=fake.base_url, media_base=fake.base_url, cache_dir=tmp_path / "cache",
                 min_interval=0, max_retries=2, request_timeout=10)
    app = create_app(cfg)
    app.testing = True
    return app.test_client()


def post(client, png=None, **form):
    form.setdefault("prompt", "anime style")
    data = {"image": (io.BytesIO(png or make_png()), "frame.png"), **form}
    return client.post("/stylize", data=data, content_type="multipart/form-data")


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.get_json()
    assert body["status"] == "ok" and body["has_key"] is True
    assert "test-key" not in r.get_data(as_text=True)


def test_stylize_uses_edits_with_bearer_and_multipart(client, fake):
    r = post(client, model="black-forest-labs/flux.2-klein-4b", seed="7", width="32", height="24")
    assert r.status_code == 200 and r.headers["X-Via"] == "edits" and r.headers["X-Cache"] == "MISS"
    out = Image.open(io.BytesIO(r.data))
    assert out.size == (32, 24)  # прокси приводит к размеру кадра (фейк отдаёт +рамку)
    kind, form, auth = fake.state["calls"][0]
    assert kind == "edits" and auth == "Bearer test-key"
    assert form["model"] == "black-forest-labs/flux.2-klein-4b" and form["size"] == "32x24" and form["seed"] == "7"
    assert form["prompt"] == "anime style" and form["response_format"] == "b64_json"


def test_cache_hit_does_not_call_upstream(client, fake):
    png = make_png()
    assert post(client, png).headers["X-Cache"] == "MISS"
    n = len(fake.state["calls"])
    r = post(client, png)
    assert r.headers["X-Cache"] == "HIT" and len(fake.state["calls"]) == n
    assert post(client, png, prompt="different").headers["X-Cache"] == "MISS"


def test_negative_prompt_is_appended(client, fake):
    post(client, negative_prompt="blurry")
    assert fake.state["calls"][0][1]["prompt"] == "anime style. Avoid: blurry"


def test_retry_on_429_then_success(client, fake):
    fake.state["edits_429"] = 1
    r = post(client)
    assert r.status_code == 200 and r.headers["X-Via"] == "edits"
    assert [c[0] for c in fake.state["calls"]].count("edits") == 2


def test_fallback_to_get_image_with_uploaded_url(client, fake):
    fake.state["edits_fail"] = -1  # edits всегда 500
    r = post(client, width="32", height="24")
    assert r.status_code == 200 and r.headers["X-Via"] == "get-image"
    kinds = [c[0] for c in fake.state["calls"]]
    assert "upload" in kinds and kinds[-1] == "get-image"
    get_call = fake.state["calls"][-1]
    assert get_call[1]["image"].startswith(fake.base_url + "/media/")
    assert get_call[1]["model"] == "black-forest-labs/flux.1-kontext-pro"
    assert get_call[2] == "Bearer test-key"
    assert Image.open(io.BytesIO(r.data)).size == (32, 24)


def test_fallback_with_public_image_url_skips_edits_and_upload(client, fake):
    fake.state["edits_fail"] = -1
    # image_url указывает на публичный URL (тут — на фейк-медиа)
    import requests
    url = requests.post(fake.base_url + "/upload", files={"file": ("a.png", make_png(), "image/png")},
                        headers={"Authorization": "Bearer test-key"}).json()["url"]
    fake.state["calls"].clear()
    r = post(client, image_url=url)
    assert r.status_code == 200 and r.headers["X-Via"] == "get-image"
    assert [c[0] for c in fake.state["calls"]] == ["get-image"]


def test_both_paths_fail_returns_502(client, fake):
    fake.state["edits_fail"] = -1
    fake.state["expected_key"] = "other"  # upload тоже вернёт 401
    r = post(client)
    assert r.status_code in (401, 502) and "error" in r.get_json()


def test_missing_key_gives_clear_error(fake, tmp_path):
    cfg = Config(api_key="", api_base=fake.base_url, media_base=fake.base_url, cache_dir=tmp_path / "c", min_interval=0)
    c = create_app(cfg).test_client()
    r = post(c)
    assert r.status_code in (401, 502) and "POLLINATIONS_API_KEY" in r.get_json()["error"]


def test_validation_errors(client):
    assert client.post("/stylize", data={"prompt": "x"}, content_type="multipart/form-data").status_code == 400
    assert post(client, prompt="").status_code == 400


def test_sdapi_img2img_and_txt2img(client):
    b64 = base64.b64encode(make_png()).decode()
    r = client.post("/sdapi/v1/img2img", json={"prompt": "p", "init_images": [b64], "width": 32, "height": 24})
    assert r.status_code == 200 and Image.open(io.BytesIO(base64.b64decode(r.get_json()["images"][0]))).size == (32, 24)
    r = client.post("/sdapi/v1/txt2img", json={"prompt": "p", "width": 40, "height": 30})
    assert r.status_code == 200 and Image.open(io.BytesIO(base64.b64decode(r.get_json()["images"][0]))).size == (40, 30)


def test_backend_without_fcntl_still_works(fake, tmp_path, monkeypatch):
    from pollinations_proxy import backend
    monkeypatch.setattr(backend, "fcntl", None)  # имитация Windows
    cfg = Config(api_key="test-key", api_base=fake.base_url, media_base=fake.base_url, cache_dir=tmp_path / "c",
                 min_interval=0.05)
    out, via = PollinationsBackend(cfg).img2img(make_png(), "x")
    assert via == "edits" and out[:4] == b"\x89PNG"


def test_rate_limiter_enforces_interval(tmp_path):
    import time
    from pollinations_proxy.backend import RateLimiter
    rl = RateLimiter(0.3, str(tmp_path / "lock"))
    t = time.time()
    rl.wait(); rl.wait(); rl.wait()
    assert time.time() - t >= 0.55


def test_no_secrets_in_repo():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    import re
    pat = re.compile(r"(sk_[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
    for d, _dirs, files in os.walk(root):
        if "__pycache__" in d or ".pytest_cache" in d:
            continue
        for f in files:
            if f.endswith((".py", ".yml", ".yaml", ".md", ".txt")):
                assert not pat.search(open(os.path.join(d, f), encoding="utf-8").read()), f


def test_cache_key_ignores_png_metadata(client, fake):
    from PIL.PngImagePlugin import PngInfo
    im = Image.new("RGB", (32, 24), (5, 6, 7))
    outs = []
    for text in ("render time 1.0s", "render time 2.0s"):
        b = io.BytesIO()
        meta = PngInfo(); meta.add_text("Time", text)
        im.save(b, format="PNG", pnginfo=meta)
        outs.append(b.getvalue())
    assert outs[0] != outs[1]
    assert post(client, outs[0]).headers["X-Cache"] == "MISS"
    assert post(client, outs[1]).headers["X-Cache"] == "HIT"
