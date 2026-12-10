"""Cut09 主链路演练：分片载荷过长禁出正式（甲路径，当班锁定口径）。

口径（禁止改口、禁止与乙路径并用）：
  超长片在主写路径的版本长度关即被拒，拒绝即终态：
  正式报文零增、拼包预览停住、残片冷库不混入超长原片、空口时延板不产生假绿。
  本演练器直接驱动 fragment.ingest_fragment 主写路径，不复制判定逻辑。
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from typing import Any

from backend.fragrelay import db
from backend.fragrelay.burst import fragment
from backend.fragrelay.relay import promoter

DEFAULT_GATEWAY = "GW-NORTH-01"
DEFAULT_VERSION = "mesh-burst-v3"
MEMORY_BUDGET = fragment.OVERSIZE_INGEST_MEMORY_BUDGET


def _checksum(seq: int, raw: bytes) -> str:
    h = hashlib.sha256()
    h.update(str(seq).encode())
    h.update(raw)
    return h.hexdigest()


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _packet(
    session_key: str,
    seq: int,
    total: int,
    raw: bytes,
    gateway_code: str,
    version_tag: str,
) -> fragment.FragmentPacket:
    return fragment.FragmentPacket(
        session_key=session_key,
        seq_no=seq,
        total=total,
        payload_b64=_b64(raw),
        checksum_hex=_checksum(seq, raw),
        gateway_code=gateway_code,
        version_tag=version_tag,
    )


def _count(table: str, where: str = "", params: tuple[Any, ...] = ()) -> int:
    with db.transaction() as conn:
        row = db.fetch_one(conn, f"SELECT COUNT(*) AS c FROM {table} {where}", params)
        return int(row["c"]) if row else 0


def _session_fragment_count(session_key: str) -> int:
    with db.transaction() as conn:
        row = db.fetch_one(
            conn,
            "SELECT COUNT(*) AS c FROM fragment_ingress f JOIN burst_sessions s ON s.id=f.session_id "
            "WHERE s.session_key=?",
            (session_key,),
        )
        return int(row["c"]) if row else 0


def handle(payload: dict[str, Any]) -> dict[str, Any]:
    gateway_code = str(payload.get("gateway_code") or DEFAULT_GATEWAY)
    version_tag = str(payload.get("version_tag") or DEFAULT_VERSION)
    run_id = payload.get("run_id") or f"CUT09-{uuid.uuid4().hex[:10]}"

    with db.transaction() as conn:
        ver = db.fetch_one(
            conn,
            "SELECT * FROM protocol_versions WHERE version_tag=?",
            (version_tag,),
        )
    if not ver:
        raise ValueError(f"协议版本未登记 {version_tag}")

    limit = int(ver["max_payload_bytes"])
    promotable = bool(int(ver["is_promotable"]))

    # 复现基线：吐出前正式报文册条数（题面要求的已知量）。
    formal_before = _count("formal_messages")
    cold_before = _count("cold_fragments")
    air_before = _count("air_latency_board")

    # 对照：一块恰在上限内的可升版本载荷，必须走通主链路。
    control_key = f"{run_id}-CTL"
    control_raw = b"a" * min(limit, 64)
    control = _packet(control_key, 0, 1, control_raw, gateway_code, version_tag)
    control_result = fragment.ingest_fragment(control)

    # 失败现象甲：一块更长的超长片（超过登记上限 1 字节起，可按倍数加压）。
    over_factor = int(payload.get("oversize_factor") or 1)
    over_len = limit + 1 if over_factor <= 1 else limit * over_factor + 1
    over_key = f"{run_id}-OVER"
    over_raw = b"z" * over_len
    over_packet = _packet(over_key, 0, 1, over_raw, gateway_code, version_tag)
    over_blocked: dict[str, Any] = {}
    try:
        fragment.ingest_fragment(over_packet)
    except fragment.OversizePayloadError as exc:
        over_blocked = {
            "blocked": True,
            "payload_len": exc.payload_len,
            "limit": exc.limit,
            "version_tag": exc.version_tag,
            "detail": str(exc),
        }

    # 争用失败现象：两块超长片同时投向同一会话，两条正式都不得吐出。
    contention_key = f"{run_id}-RACE"
    race_a = _packet(contention_key, 0, 2, b"q" * (limit + 1), gateway_code, version_tag)
    race_b = _packet(contention_key, 1, 2, b"r" * (limit + 1), gateway_code, version_tag)
    race: list[dict[str, Any]] = []
    for pkt in (race_a, race_b):
        try:
            fragment.ingest_fragment(pkt)
            race.append({"seq_no": pkt.seq_no, "blocked": False})
        except fragment.OversizePayloadError as exc:
            race.append(
                {"seq_no": pkt.seq_no, "blocked": True, "payload_len": exc.payload_len, "limit": exc.limit}
            )

    # 终态同源核对（五面一致，缺一处即假绿）。
    formal_after = _count("formal_messages")
    cold_after = _count("cold_fragments")
    air_after = _count("air_latency_board")

    control_formal = promoter.get_formal_by_uid(control_key) if promotable else None
    over_fragments = _session_fragment_count(over_key)
    race_fragments = _session_fragment_count(contention_key)

    with db.transaction() as conn:
        over_preview = db.fetch_one(
            conn,
            "SELECT p.* FROM reassembly_preview p JOIN burst_sessions s ON s.id=p.session_id "
            "WHERE s.session_key=?",
            (over_key,),
        )
        race_preview = db.fetch_one(
            conn,
            "SELECT p.* FROM reassembly_preview p JOIN burst_sessions s ON s.id=p.session_id "
            "WHERE s.session_key=?",
            (contention_key,),
        )

    formal_delta = formal_after - formal_before
    cold_delta = cold_after - cold_before
    air_delta = air_after - air_before

    # 同源判定：所有面必须讲同一个结局——超长即拒、正式零增（对照片除外）。
    same_source = (
        bool(over_blocked.get("blocked"))
        and all(item.get("blocked") for item in race)
        and over_fragments == 0
        and race_fragments == 0
        and over_preview is None
        and race_preview is None
        and cold_delta == 0
        and air_delta == 0
        and formal_delta == (1 if promotable and control_formal else 0)
        and (not promotable or control_formal is not None)
    )

    return {
        "status": "enforced" if same_source else "green_risk",
        "cut": "cut09_oversize_payload",
        "policy": "甲路径-分片载荷过长禁出正式（入站长度关硬隔离，不启用冷库裁剪确认）",
        "run_id": run_id,
        "version_tag": version_tag,
        "registered_limit_bytes": limit,
        "memory_budget_bytes": MEMORY_BUDGET,
        "reproduction": {
            "formal_messages_before": formal_before,
            "control": {
                "session_key": control_key,
                "payload_len": len(control_raw),
                "ingest_status": control_result["status"],
                "promoted": bool(control_result.get("promoted")),
                "formal_registered": control_formal is not None,
            },
            "oversize": {
                "session_key": over_key,
                "payload_len": over_len,
                **over_blocked,
                "ingress_rows": over_fragments,
                "preview_frozen": over_preview is None,
            },
            "contention": {
                "session_key": contention_key,
                "attempts": race,
                "ingress_rows": race_fragments,
                "preview_frozen": race_preview is None,
            },
        },
        "surfaces": {
            "formal_before": formal_before,
            "formal_after": formal_after,
            "formal_delta": formal_delta,
            "cold_delta": cold_delta,
            "air_board_delta": air_delta,
        },
        "same_source_consistent": same_source,
    }
