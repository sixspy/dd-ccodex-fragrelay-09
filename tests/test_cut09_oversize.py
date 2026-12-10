"""cut09 分片载荷过长禁出正式 —— 甲路径主链路验收测试。

覆盖题面：
  复现（可升版本上限对照 + 更长载荷 + 吐出前正式条数）
  失败甲：超长片不吐正式、拼包预览停住
  失败乙的同源面：空口时延板不画假绿、预览不展示完整正文
  争用：两块超长片同会话，两条正式都不吐
  第二目标：循环投喂超长载荷，内存尖峰与超长字节脱钩、留在预算内
  终态同源：载荷长度 / 正式吐出 / 时延尖峰三面一致
"""

from __future__ import annotations

import base64
import hashlib
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from backend.fragrelay import db
from backend.fragrelay.app import app
from backend.fragrelay.burst import fragment
from backend.fragrelay.relay import promoter
from backend.fragrelay.burst.cuts import cut09_oversize_payload as cut09

GW = "GW-NORTH-01"
VER = "mesh-burst-v3"
LAB_VER = "mesh-burst-lab"
LIMIT = 4096
LAB_LIMIT = 512


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FRAGRELAY_DB", str(tmp_path / "cut09.sqlite"))
    db.reset_database_for_tests()
    from backend.fragrelay.seed import bootstrap_database

    bootstrap_database()
    return TestClient(app)


def _token(client: TestClient) -> str:
    res = client.post("/api/auth/login", json={"username": "mesh01", "password": "mesh01"})
    assert res.status_code == 200
    return res.json()["token"]


def _checksum(seq: int, raw: bytes) -> str:
    h = hashlib.sha256()
    h.update(str(seq).encode())
    h.update(raw)
    return h.hexdigest()


def _packet(session_key: str, seq: int, total: int, raw: bytes, version_tag: str = VER):
    return fragment.FragmentPacket(
        session_key=session_key,
        seq_no=seq,
        total=total,
        payload_b64=base64.b64encode(raw).decode(),
        checksum_hex=_checksum(seq, raw),
        gateway_code=GW,
        version_tag=version_tag,
    )


def _formals() -> int:
    with db.transaction() as conn:
        row = db.fetch_one(conn, "SELECT COUNT(*) AS c FROM formal_messages")
        return int(row["c"])


def _ingress_count(session_key: str) -> int:
    with db.transaction() as conn:
        row = db.fetch_one(
            conn,
            "SELECT COUNT(*) AS c FROM fragment_ingress f JOIN burst_sessions s ON s.id=f.session_id "
            "WHERE s.session_key=?",
            (session_key,),
        )
        return int(row["c"]) if row else 0


def _preview(session_key: str):
    with db.transaction() as conn:
        return db.fetch_one(
            conn,
            "SELECT p.* FROM reassembly_preview p JOIN burst_sessions s ON s.id=p.session_id "
            "WHERE s.session_key=?",
            (session_key,),
        )


def test_reproduction_control_vs_oversize(fresh_db):
    """题面复现：上限内对照片走通并升册；超长片被拒，正式条数零增于超长片。"""
    before = _formals()

    control = _packet("MSG-CTL", 0, 1, b"a" * LIMIT)
    r = fragment.ingest_fragment(control)
    assert r["status"] == "accepted"
    assert r["promoted"] is not None
    assert _formals() == before + 1  # 只有对照片贡献一条正式

    over = _packet("MSG-OVER", 0, 1, b"z" * (LIMIT + 1))
    with pytest.raises(fragment.OversizePayloadError) as ei:
        fragment.ingest_fragment(over)
    assert ei.value.payload_len == LIMIT + 1
    assert ei.value.limit == LIMIT

    assert _formals() == before + 1  # 超长片：正式零增
    assert _ingress_count("MSG-OVER") == 0  # 超长片不入账
    assert _preview("MSG-OVER") is None  # 无会话、无预览行


def test_failure_a_preview_freezes_and_formal_zero(fresh_db):
    """失败现象甲：合法片后投超长片，预览停住不再往下拼，正式不增。"""
    formal_before = _formals()
    fragment.ingest_fragment(_packet("MSG-A", 0, 2, b"hello-"))
    snapshot_before = _preview("MSG-A")
    assert snapshot_before is not None
    assert snapshot_before["assembled_preview"] == "hello-"

    with pytest.raises(fragment.OversizePayloadError):
        fragment.ingest_fragment(_packet("MSG-A", 1, 2, b"x" * (LIMIT + 1)))

    snapshot_after = _preview("MSG-A")
    assert snapshot_after["assembled_preview"] == "hello-"  # 停住，未拼入超长正文
    assert snapshot_after["preview_bytes"] == snapshot_before["preview_bytes"]
    assert _formals() == formal_before  # 超长片零增正式


def test_latency_board_no_false_green_and_cold_clean(fresh_db):
    """失败乙的同源面：超长投喂不产生空口样本（更无假绿），冷库不收超长原片。"""
    with db.transaction() as conn:
        air_before = int(db.fetch_one(conn, "SELECT COUNT(*) AS c FROM air_latency_board")["c"])
        cold_before = int(db.fetch_one(conn, "SELECT COUNT(*) AS c FROM cold_fragments")["c"])

    for _ in range(5):
        with pytest.raises(fragment.OversizePayloadError):
            fragment.ingest_fragment(_packet("MSG-AIR", 0, 1, b"y" * (LIMIT + 1024)))

    with db.transaction() as conn:
        air_after = int(db.fetch_one(conn, "SELECT COUNT(*) AS c FROM air_latency_board")["c"])
        cold_after = int(db.fetch_one(conn, "SELECT COUNT(*) AS c FROM cold_fragments")["c"])
    assert air_after == air_before  # 超长片不产生时延尖峰，板上无假绿来源
    assert cold_after == cold_before  # 甲路径：超长片不进残片冷库

    # 真实越阈样本仍如实标红，时延板本身不说谎
    from backend.fragrelay.airperf import sampler

    with db.transaction() as conn:
        gw = db.fetch_one(conn, "SELECT id FROM mesh_gateways WHERE gateway_code=?", (GW,))
        row = sampler.record_sample(int(gw["id"]), 240.0, note="cut09 真实越阈")
    assert row["within_budget"] == 0


def test_contention_two_oversize_same_session_no_formal(fresh_db):
    """争用失败现象：两块超长片同投同一会话，两条正式都不吐出、零入账。"""
    before = _formals()
    packets = [
        _packet("MSG-RACE", 0, 2, b"q" * (LIMIT + 1)),
        _packet("MSG-RACE", 1, 2, b"r" * (LIMIT + 1)),
    ]
    errors = []

    def feed(pkt):
        try:
            fragment.ingest_fragment(pkt)
        except fragment.OversizePayloadError as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(feed, packets))

    assert len(errors) == 2
    assert _ingress_count("MSG-RACE") == 0
    assert _preview("MSG-RACE") is None
    assert _formals() == before


def test_promoter_guard_blocks_oversize_from_any_write_path(fresh_db):
    """升册闸：即便绕过入站长度关直写超长片，正式报文册仍拒绝。"""
    with db.transaction() as conn:
        gw = db.fetch_one(conn, "SELECT id FROM mesh_gateways WHERE gateway_code=?", (GW,))
        sid = db.execute(
            conn,
            "INSERT INTO burst_sessions(session_key, gateway_id, message_uid, total_fragments, version_tag) "
            "VALUES ('MSG-BYPASS',?,?,1,?)",
            (int(gw["id"]), "MSG-BYPASS", VER),
        )
        db.execute(
            conn,
            "INSERT INTO fragment_ingress(session_id, seq_no, payload_b64, payload_len, checksum_hex, source_gateway_id) "
            "VALUES (?,?,?,?,?,?)",
            (sid, 0, base64.b64encode(b"x" * (LIMIT + 5)).decode(), LIMIT + 5, "00", int(gw["id"])),
        )
        from backend.fragrelay.burst import bitmap

        bitmap.mark_received(conn, sid, 0, 1)
        promoted = promoter.try_promote_session(conn, sid)

    assert promoted is None
    assert promoter.get_formal_by_uid("MSG-BYPASS") is None
    events = [e["event_code"] for e in __import__(
        "backend.fragrelay.relay.journal_reader", fromlist=["list_events"]
    ).list_events(session_id=sid)]
    assert "promotion_blocked_oversize" in events


def test_memory_peak_decoupled_from_oversize_bytes(fresh_db):
    """第二目标：超长载荷循环投喂，尖峰字节留在预算内，不随载荷变长而越线。

    大包（2 MiB，约为登记上限 500 倍）在测量区外构造，
    测量区只覆盖主写路径 ingest_fragment 的拒绝过程。
    """
    big = b"m" * (2 * 1024 * 1024)
    packets = [_packet(f"MSG-MEM-{i}", 0, 1, big) for i in range(20)]

    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        for pkt in packets:
            with pytest.raises(fragment.OversizePayloadError):
                fragment.ingest_fragment(pkt)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak <= fragment.OVERSIZE_INGEST_MEMORY_BUDGET, (
        f"内存尖峰 {peak} 越线预算 {fragment.OVERSIZE_INGEST_MEMORY_BUDGET}"
    )


def test_oversize_never_invokes_b64_decode(fresh_db, monkeypatch):
    """内存关佐证：超长片在长度关被截，payload_bytes 解码路径不被调用。"""
    def guarded_decode(*args, **kwargs):
        raise AssertionError("超长片不得触发 base64 解码")

    monkeypatch.setattr(base64, "b64decode", guarded_decode)
    with pytest.raises(fragment.OversizePayloadError):
        fragment.ingest_fragment(_packet("MSG-NODEC", 0, 1, b"n" * (LIMIT + 1)))
    # patch 由 pytest 收尾还原，不手动 undo（会连带撤销夹具的 FRAGRELAY_DB）


def test_compliant_fragment_still_decodes_and_ingests(fresh_db):
    """对照：合规片正常解码入站，长度关不影响正常突发。"""
    ok = fragment.ingest_fragment(_packet("MSG-DEC", 0, 1, b"ok"))
    assert ok["status"] == "accepted"
    assert ok["preview"]["text"] == "ok"


def test_decoded_b64_len_arith_matches_real_decoding(fresh_db):
    """纯算术长度估算与真实解码长度一致（含补位与空白），不能误放行或误拒。"""
    samples = [b"", b"a", b"ab", b"abc", b"abcd", bytes(range(256)), b"x" * 4096, b"y" * 4097]
    for raw in samples:
        enc = base64.b64encode(raw).decode()
        assert fragment.decoded_b64_len(enc) == len(base64.b64decode(enc))
        padded = "  " + enc[: len(enc) // 2] + "\n" + enc[len(enc) // 2 :]
        assert fragment.decoded_b64_len(padded) == len(base64.b64decode(padded))


def test_cut09_endpoint_enforces_live_and_same_source(client):
    """cut09 端点走真实主写路径，返回终态同源证据，状态 enforced。"""
    token = _token(client)
    res = client.post(
        "/api/cuts/cut09",
        json={"version_tag": VER, "oversize_factor": 8},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "enforced"
    assert body["same_source_consistent"] is True
    repro = body["reproduction"]
    assert repro["control"]["formal_registered"] is True
    assert repro["oversize"]["blocked"] is True
    assert repro["oversize"]["ingress_rows"] == 0
    assert repro["oversize"]["preview_frozen"] is True
    assert all(a["blocked"] for a in repro["contention"]["attempts"])
    assert repro["contention"]["ingress_rows"] == 0
    assert body["surfaces"]["formal_delta"] == 1  # 仅对照片一条
    assert body["surfaces"]["cold_delta"] == 0
    assert body["surfaces"]["air_board_delta"] == 0
    assert body["registered_limit_bytes"] == LIMIT


def test_ingest_api_returns_400_and_five_surfaces_consistent(client):
    """HTTP 面：超长片 400；五面（预览/登录/冷库/时延板/正式册）同源一致。"""
    token = _token(client)
    h = {"Authorization": f"Bearer {token}"}

    formal_before = len(client.get("/api/formal/messages", headers=h).json())
    cold_before = client.get("/api/cold/list", headers=h).json()["summary"]["total"]
    air_before = len(client.get("/api/airperf/board", headers=h).json())

    raw = b"z" * (LIMIT + 1)
    body = {
        "session_key": "MSG-HTTP-OVER",
        "seq_no": 0,
        "total": 1,
        "payload_b64": base64.b64encode(raw).decode(),
        "checksum_hex": _checksum(0, raw),
        "gateway_code": GW,
        "version_tag": VER,
    }
    res = client.post("/api/burst/ingest", json=body, headers=h)
    assert res.status_code == 400
    assert "禁出正式" in res.json()["detail"]

    # 正式册零增
    assert len(client.get("/api/formal/messages", headers=h).json()) == formal_before
    # 冷库零增
    assert client.get("/api/cold/list", headers=h).json()["summary"]["total"] == cold_before
    # 时延板零增
    assert len(client.get("/api/airperf/board", headers=h).json()) == air_before
    # 预览查无此会话（404），拼包不展示超长正文
    miss = client.get("/api/preview/MSG-HTTP-OVER", headers=h)
    assert miss.status_code == 404
    # 登录面仍可用（同源系统未被异常打挂）
    again = client.post("/api/auth/login", json={"username": "mesh01", "password": "mesh01"})
    assert again.status_code == 200 and again.json()["token"]


def test_protocol_versions_endpoint_exposes_limit(client):
    token = _token(client)
    rows = client.get(
        "/api/protocol/versions", headers={"Authorization": f"Bearer {token}"}
    ).json()
    v3 = next(r for r in rows if r["version_tag"] == VER)
    assert v3["max_payload_bytes"] == LIMIT
    lab = next(r for r in rows if r["version_tag"] == LAB_VER)
    assert lab["max_payload_bytes"] == LAB_LIMIT


def test_lab_version_uses_its_own_registered_limit(fresh_db):
    """不同版本各按各的登记上限；lab 512 字节上限同样硬隔离。"""
    formal_before = _formals()
    ok = fragment.ingest_fragment(_packet("MSG-LAB-OK", 0, 1, b"a" * LAB_LIMIT, LAB_VER))
    assert ok["status"] == "accepted"
    with pytest.raises(fragment.OversizePayloadError) as ei:
        fragment.ingest_fragment(_packet("MSG-LAB-OVER", 0, 1, b"b" * (LAB_LIMIT + 1), LAB_VER))
    assert ei.value.limit == LAB_LIMIT
    assert _formals() == formal_before  # lab 不可升册，且超长片不产生正式
