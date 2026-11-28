"""HTTP 层测试：页面可渲染、API 语义、并发请求不破坏一致性。"""
import threading

import pytest

from app.db import connect
from app.routes import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "web.db")
    app.config["TESTING"] = True
    return app.test_client()


def test_all_pages_render(client):
    for path in [
        "/", "/scenario/reorg", "/scenario/reorg/blocks",
        "/scenario/reorg/balances", "/scenario/reorg/payments",
        "/scenario/reorg/journal", "/scenario/reorg/ops",
        "/scenario/math/blocks", "/scenario/triple",
    ]:
        r = client.get(path)
        assert r.status_code == 200, path


def test_api_lifecycle_and_rejection(client):
    r = client.get("/api/scenario/reorg")
    assert r.status_code == 200
    assert r.get_json()["invariant_ok"] is True

    r = client.post("/api/scenario/reorg/pay-all")
    assert r.status_code == 200 and r.get_json()["paid_sats"] == 1000

    r = client.post("/api/scenario/reorg/pay", json={"miner_no": 2})
    assert r.status_code == 409
    assert r.get_json()["rejected"] is True

    r = client.post("/api/scenario/reorg/tip", json={"label": "C5"})
    assert r.status_code == 200

    snap = client.get("/api/scenario/reorg").get_json()
    bal = {m["miner_no"]: m["balance"] for m in snap["miners"]}
    assert bal == {1: -107, 2: -85, 3: -125}


def test_form_post_redirects_and_flashes(client):
    r = client.post("/ui/scenario/reorg/tip",
                    data={"label": "C3"}, follow_redirects=True)
    assert r.status_code == 200
    assert "已选定链尖".encode() in r.data or "已选定链尖" in r.text


def test_concurrent_http_requests(tmp_path):
    app = create_app(tmp_path / "conc.db")
    errors = []

    def hit(seed):
        try:
            c = app.test_client()
            for i in range(10):
                if (seed + i) % 3 == 0:
                    c.post("/api/scenario/reorg/tip", json={"label": "C5"})
                elif (seed + i) % 3 == 1:
                    c.post("/api/scenario/reorg/tip", json={"label": "A3"})
                else:
                    c.post("/api/scenario/reorg/pay", json={"miner_no": (i % 3) + 1})
                r = c.get("/api/scenario/reorg")
                assert r.status_code == 200
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=hit, args=(s,)) for s in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert errors == []

    conn = connect(tmp_path / "conc.db")
    try:
        from app import engine
        snap = engine.build_snapshot(conn, "reorg")
        assert snap["invariant_ok"] is True
    finally:
        conn.close()
