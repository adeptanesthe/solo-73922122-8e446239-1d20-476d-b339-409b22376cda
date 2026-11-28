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
        "/scenario/backfill", "/scenario/backfill/blocks",
        "/scenario/backfill/balances", "/scenario/backfill/ops",
    ]:
        r = client.get(path)
        assert r.status_code == 200, path


def test_receipt_pages_and_api_lifecycle(client):
    snap = client.get("/api/scenario/backfill").get_json()
    b2 = next(b for b in snap["blocks"] if b["label"] == "B2")
    assert b2["receipt_status"] == "pending"  # 初始无回执，暂缓分账

    # 表单粘贴：PRG 302。
    r = client.post("/ui/scenario/backfill/receipts", data={
        "block_id": b2["id"],
        "receipts_text": "12,1,有效\n10,3,有效\n9,2,有效\n8,1,有效\n",
    })
    assert r.status_code == 302
    snap = client.get("/api/scenario/backfill").get_json()
    b2 = next(b for b in snap["blocks"] if b["label"] == "B2")
    assert len(b2["receipts"]) == 4
    assert b2["preview"]["receipt_missing_text"] == "1-7、11"

    # 同号内容冲突 -> 400，整批退回。
    r = client.post("/api/scenario/backfill/receipts",
                    json={"block_label": "B2", "text": "10,2,有效"})
    assert r.status_code == 400 and "整批退回" in r.get_json()["error"]
    # 无法解析 -> 409 业务拒绝。
    r = client.post("/api/scenario/backfill/receipts",
                    json={"block_label": "B2", "text": "坏行"})
    assert r.status_code == 409 and r.get_json()["rejected"] is True

    # 幂等重送 + 补齐（含一张作废回执）-> 自动分账。
    r = client.post("/api/scenario/backfill/receipts", json={
        "block_label": "B2",
        "text": "8,1,有效\n7,4,有效\n11,4,作废\n",
    })
    assert r.status_code == 200
    body = r.get_json()
    assert body["inserted"] == 2 and body["duplicates"] == 1
    assert body["receipt_complete"] is True
    snap = client.get("/api/scenario/backfill").get_json()
    b2 = next(b for b in snap["blocks"] if b["label"] == "B2")
    assert {x["miner_no"]: x["amount"] for x in b2["preview"]["rows"]} == \
        {1: 401, 2: 201, 3: 201, 4: 200}
    assert snap["invariant_ok"] is True

    html = client.get("/scenario/backfill/blocks").text
    for token in ("校验回执", "暂缓分账", "登记本批回执", "缺号"):
        assert token in html


def test_billion_cutoff_block_renders_without_materializing_window(client):
    # 十亿截止号块页面必须能正常渲染（不物化窗口、不超时）。
    r = client.get("/scenario/backfill/blocks")
    assert r.status_code == 200 and "1000000000" in r.text
    r = client.post("/api/scenario/backfill/tip", json={"label": "E3"})
    assert r.status_code == 200
    r = client.post("/api/scenario/backfill/receipts", json={
        "block_label": "E2",
        "text": ("999999996,1,有效\n999999997,2,有效\n999999998,3,有效\n"
                 "999999999,4,有效\n1000000000,1,有效\n999999995,4,作废\n"),
    })
    assert r.status_code == 200 and r.get_json()["receipt_complete"] is True
    snap = client.get("/api/scenario/backfill").get_json()
    e2 = next(b for b in snap["blocks"] if b["label"] == "E2")
    assert e2["preview"]["window_start"] == 999999996
    assert {x["miner_no"]: x["amount"] for x in e2["preview"]["rows"]} == \
        {1: 311, 2: 156, 3: 155, 4: 155}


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
