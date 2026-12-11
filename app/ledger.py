"""机台工单台账：持久化的工单 / 交班快照 / 在线整理。

在原有「无状态单文件补绣」能力之上，本模块提供落盘的机台工单台账：

* 上传平绣 DST **开单**：落针累计从 0 计，解析校验（截断 / 非 DST 直接拒收，
  不落任何数据），花样按内容哈希去重保存；
* 每次填**非负实绣数与拆退数**更新累计：
  ``新累计 = 原累计 + 实绣 - 拆退``，拆退过头（新累计为负）、越界
  （新累计超过总落针数）、对已停用单（绣满 / 结单）的改动一律拒收，**现态不变**；
* 未完单可查下一针的**原针号与色段**，并下载补绣件——补绣件直接复用
  :func:`app.repair.build_repair_bytes`，与原单文件页面在同一累计值下生成的
  补绣件**逐字节一致**；
* **交班快照**冻结当刻全部工单，之后可随时查看当刻各单，并为当刻未完单
  下载当刻补绣件，不受后续拆补、结单与整理影响；
* **在线整理**回收没有任何未完单 / 快照补绣需要的花样，以及旧记录，期间
  所有并发读写下载不报错、不丢已确认改动；
* 所有落盘走「同目录临时文件 + fsync + 原子 rename」，落盘或整理半途强停后，
  连续重启：未确认（未完成 rename / 已被替换）的改动无效，已确认的工单、
  快照与补绣能力不变（补绣件由不可变花样 + 累计值确定性生成，随时可重放）。

仅使用 Python 标准库。数据目录结构：::

    <data_dir>/
      patterns/<sha256>.dst          不可变花样（内容寻址，天然去重）
      patterns/<sha256>.meta.json   花样元信息（针数 / 色段边界等）
      orders/WO-xxxxxx.json         每个工单一个 JSON（原子替换）
      snapshots/SS-xxxxxx.json      每份交班快照一个 JSON（冻结，永不回收）
      seq.json                      工单号 / 快照号的单调序列
      *.tmp                         原子写的临时文件（重启时清理）
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
import threading
import uuid
from bisect import bisect_left
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .dst_model import DstDocument, parse_dst
from .repair import build_repair_bytes

# ---------------------------------------------------------------------------
# 常量与异常
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1
# 工单文件内保留的最近更新条数；高频拆补按 EVENT_STRIDE 次登记一条汇总，
# 保证 1000 次拆补的工单文件也只有百行级 JSON（容量验收关键）。
EVENT_RING_LIMIT = 20
EVENT_STRIDE = 10
MACHINE_MAX_LEN = 64
NOTE_MAX_LEN = 200

STATUS_ACTIVE = "active"       # 未完单：可继续拆补、可下补绣件
STATUS_COMPLETED = "completed"  # 绣满（累计 == 总落针数），自动停用
STATUS_CLOSED = "closed"       # 人工结单，停用


class LedgerError(Exception):
    """台账相关错误基类（HTTP 状态由子类决定）。"""


class NotFoundError(LedgerError):
    """工单 / 快照 / 花样不存在（HTTP 404）。"""


class ConflictError(LedgerError):
    """当前状态不允许该操作（HTTP 409）：拆退过头、越界、改动停用单等。"""


class BadInputError(LedgerError):
    """请求参数不合法（HTTP 400）。"""


def _now_iso() -> str:
    """UTC ISO-8601 时间戳（秒级，带 Z 后缀），仅用于展示与排序。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _non_negative_int(value: Any, field: str) -> int:
    """把实绣 / 拆退数解析为非负整数；拒绝负数、小数、非数字。"""
    if isinstance(value, bool):
        raise BadInputError(f"{field}必须是非负整数。")
    if isinstance(value, int):
        n = value
    else:
        if value is None or str(value).strip() == "":
            raise BadInputError(f"缺少必填字段 {field}。")
        text = str(value).strip()
        if not re.fullmatch(r"\d+", text):
            raise BadInputError(f"{field}必须是非负整数，收到 {value!r}。")
        n = int(text)
    if n < 0:
        raise BadInputError(f"{field}不能为负数。")
    return n


def _clean_text(value: Any, field: str, limit: int, default: str) -> str:
    if value is None or str(value).strip() == "":
        return default
    text = str(value).strip()
    if len(text) > limit:
        raise BadInputError(f"{field}长度不能超过 {limit} 个字符。")
    return text


# ---------------------------------------------------------------------------
# 台账存储
# ---------------------------------------------------------------------------

class LedgerStore:
    """线程安全的工单台账存储。

    所有公开方法都在同一把可重入锁下串行化状态变更；读操作也在锁内取一致
    快照，保证在线整理与并发读写同时进行时不会读到半更新状态。文件写入全部
    经过 :meth:`_atomic_write`，崩溃后只可能留下未 rename 的 ``*.tmp``。
    """

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.root = Path(data_dir)
        self.patterns_dir = self.root / "patterns"
        self.orders_dir = self.root / "orders"
        self.snapshots_dir = self.root / "snapshots"
        for d in (self.root, self.patterns_dir, self.orders_dir, self.snapshots_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._orders: dict[str, dict[str, Any]] = {}
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._pattern_meta: dict[str, dict[str, Any]] = {}
        # 完整 DstDocument（含全部记录对象，24k 针时可达数 MiB）不做长期缓存：
        # 补绣是低频操作，按需解析、用完即由 GC 回收，避免峰值内存随花样累积。
        self._seq: dict[str, int] = {"order": 0, "snapshot": 0}
        self._recover()

    # ------------------------------------------------------------------ 基础
    def _recover(self) -> None:
        """启动恢复：清理临时文件，载入已确认的花样 / 工单 / 快照 / 序列。"""
        for tmp in self.root.rglob("*.tmp"):
            try:
                tmp.unlink()
            except OSError:
                pass

        seq_path = self.root / "seq.json"
        if seq_path.is_file():
            try:
                seq = json.loads(seq_path.read_text(encoding="utf-8"))
                if isinstance(seq, dict):
                    self._seq["order"] = int(seq.get("order", 0))
                    self._seq["snapshot"] = int(seq.get("snapshot", 0))
            except (OSError, ValueError, TypeError):
                pass

        for meta_path in sorted(self.patterns_dir.glob("*.meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                pid = meta["pattern_id"]
                blob = self._pattern_blob_path(pid)
                if blob.is_file() and blob.stat().st_size == meta.get("size"):
                    self._pattern_meta[pid] = meta
            except (OSError, ValueError, KeyError, TypeError):
                continue
        # 没有 meta 的孤立花样 blob：未确认数据，重启后不纳入索引，等整理回收。
        for blob in self.patterns_dir.glob("*.dst"):
            pid = blob.name[:-4]
            if pid not in self._pattern_meta:
                try:
                    blob.unlink()
                except OSError:
                    pass

        # 注意加载顺序：工单与快照是已确认状态，必须独立于花样保留——在线整理
        # 可能已回收它们引用的花样。先加载工单 / 快照，再以 meta 为准索引花样。
        for p in sorted(self.orders_dir.glob("*.json")):
            try:
                order = json.loads(p.read_text(encoding="utf-8"))
                if order.get("id"):
                    self._orders[order["id"]] = order
                    n = int(order["id"].split("-")[-1])
                    self._seq["order"] = max(self._seq["order"], n)
            except (OSError, ValueError, KeyError, TypeError):
                continue

        for p in sorted(self.snapshots_dir.glob("*.json")):
            try:
                snap = json.loads(p.read_text(encoding="utf-8"))
                if snap.get("id"):
                    self._snapshots[snap["id"]] = snap
                    n = int(snap["id"].split("-")[-1])
                    self._seq["snapshot"] = max(self._seq["snapshot"], n)
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _atomic_write(self, path: Path, payload: bytes) -> None:
        """同目录临时文件 + fsync + 原子 rename。

        强停在 rename 之前：目标文件保持旧内容，临时文件在下次启动被清理；
        强停在 rename 之后：目标已是完整新内容。目录 fsync 保证 rename 落盘。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with open(tmp, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        try:
            fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            # 某些文件系统不支持目录 fsync，rename 的原子性本身仍然成立。
            pass

    def _write_json(self, path: Path, obj: dict[str, Any]) -> None:
        self._atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2)
                                  + "\n").encode("utf-8"))

    def _next_id(self, kind: str, prefix: str) -> str:
        self._seq[kind] += 1
        self._write_json(self.root / "seq.json", self._seq)
        return f"{prefix}-{self._seq[kind]:06d}"

    def _pattern_blob_path(self, pattern_id: str) -> Path:
        return self.patterns_dir / f"{pattern_id}.dst"

    def _pattern_meta_path(self, pattern_id: str) -> Path:
        return self.patterns_dir / f"{pattern_id}.meta.json"

    def _order_path(self, order_id: str) -> Path:
        return self.orders_dir / f"{order_id}.json"

    def _snapshot_path(self, snapshot_id: str) -> Path:
        return self.snapshots_dir / f"{snapshot_id}.json"

    # ------------------------------------------------------------------ 花样
    def _parse_and_store_pattern(self, data: bytes, filename: str) -> tuple[str, DstDocument]:
        """解析 DST（截断 / 格式错误直接抛出，不写盘），内容寻址去重保存。"""
        doc = parse_dst(data)  # DstTruncated / DstFormatError 向上抛
        pattern_id = hashlib.sha256(data).hexdigest()
        if pattern_id not in self._pattern_meta:
            segment_ends = [seg.needle_end for seg in doc.segments]
            meta = {
                "pattern_id": pattern_id,
                "filename": filename,
                "size": len(data),
                "sha256": pattern_id,
                "needles": len(doc.stitches),
                "segments": len(doc.segments),
                "segment_ends": segment_ends,
                "stored_at": _now_iso(),
            }
            # 先写 meta 再写 blob：崩溃在中间只会留下无 blob 的 meta（被恢复忽略），
            # 绝不会出现有 blob 无 meta 的未确认花样。
            self._write_json(self._pattern_meta_path(pattern_id), meta)
            self._atomic_write(self._pattern_blob_path(pattern_id), data)
            self._pattern_meta[pattern_id] = meta
        return pattern_id, doc

    def _pattern_bytes(self, pattern_id: str) -> bytes:
        if pattern_id not in self._pattern_meta:
            raise NotFoundError(f"花样 {pattern_id} 已被整理回收或不存在。")
        path = self._pattern_blob_path(pattern_id)
        if not path.is_file():
            raise NotFoundError(f"花样文件 {pattern_id} 不存在。")
        return path.read_bytes()

    @staticmethod
    def _segment_of_needle(segment_ends: list[int], needle_no_1based: int) -> int:
        """按色段落针边界（各段最后一针的 1-based 针号）查某针所属色段。"""
        return bisect_left(segment_ends, needle_no_1based) + 1

    # ------------------------------------------------------------------ 视图
    def _order_view(self, order: dict[str, Any]) -> dict[str, Any]:
        total = order["total_needles"]
        cumulative = order["cumulative"]
        view = {
            "id": order["id"],
            "machine": order["machine"],
            "status": order["status"],
            "active": order["status"] == STATUS_ACTIVE,
            "filename": order["filename"],
            "pattern_id": order["pattern_id"],
            "total_needles": total,
            "segment_count": order["segment_count"],
            "cumulative": cumulative,
            "total_stitched": order["total_stitched"],
            "total_ripped": order["total_ripped"],
            "remaining": total - cumulative,
            "update_count": order["update_count"],
            "created_at": order["created_at"],
            "updated_at": order["updated_at"],
            "closed_at": order.get("closed_at"),
            "finished_at": order.get("finished_at"),
            "events": list(order.get("events", [])),
        }
        if order["status"] == STATUS_ACTIVE:
            next_needle = cumulative + 1
            meta = self._pattern_meta.get(order["pattern_id"])
            if meta is None:
                # 正常不会发生：未完单引用的花样不会被整理回收。防御性兜底。
                raise NotFoundError(
                    f"工单 {order['id']} 的花样已被回收，无法定位下一针色段。"
                )
            view["next_needle_no"] = next_needle
            view["next_segment_no"] = self._segment_of_needle(
                meta["segment_ends"], next_needle
            )
        else:
            view["next_needle_no"] = None
            view["next_segment_no"] = None
        return view

    # ------------------------------------------------------------------ 工单
    def create_order(
        self, data: bytes, filename: str, machine: str | None = None
    ) -> dict[str, Any]:
        """上传 DST 开单。落针累计从 0 计；截断 / 非 DST 抛错且不落任何数据。"""
        name = _clean_text(filename, "filename", 120, "upload.dst")
        mach = _clean_text(machine, "machine", MACHINE_MAX_LEN, "default")
        with self._lock:
            pattern_id, doc = self._parse_and_store_pattern(data, name)
            order_id = self._next_id("order", "WO")
            now = _now_iso()
            order = {
                "schema": SCHEMA_VERSION,
                "id": order_id,
                "machine": mach,
                "filename": name,
                "pattern_id": pattern_id,
                "total_needles": len(doc.stitches),
                "segment_count": len(doc.segments),
                "cumulative": 0,
                "total_stitched": 0,
                "total_ripped": 0,
                "status": STATUS_ACTIVE,
                "update_count": 0,
                "events": [],
                "created_at": now,
                "updated_at": now,
                "finished_at": None,
                "closed_at": None,
            }
            self._write_json(self._order_path(order_id), order)
            self._orders[order_id] = order
            return self._order_view(order)

    def list_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._order_view(o)
                    for o in sorted(self._orders.values(),
                                    key=lambda x: x["id"])]

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise NotFoundError(f"工单 {order_id} 不存在。")
            return self._order_view(order)

    def update_order(self, order_id: str, stitched: Any, ripped: Any) -> dict[str, Any]:
        """按实绣 / 拆退更新累计；任何拒收都在写盘前抛出，现态保持不变。"""
        st = _non_negative_int(stitched, "实绣数")
        rp = _non_negative_int(ripped, "拆退数")
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise NotFoundError(f"工单 {order_id} 不存在。")
            if order["status"] != STATUS_ACTIVE:
                raise ConflictError(
                    f"工单 {order_id} 已{self._status_cn(order['status'])}，"
                    "不能再登记实绣 / 拆退。"
                )
            total = order["total_needles"]
            old_cum = order["cumulative"]
            new_cum = old_cum + st - rp
            if new_cum < 0:
                raise ConflictError(
                    f"拆退过头：当前累计 {old_cum} 针，本次拆退 {rp} 针"
                    + (f"、实绣 {st} 针" if st else "")
                    + f"，新累计将为 {new_cum}（不能为负）。本次登记已拒收，累计仍为 "
                    f"{old_cum}。"
                )
            if new_cum > total:
                raise ConflictError(
                    f"越界：该花样总落针 {total} 针，当前累计 {old_cum} 针，"
                    f"本次实绣 {st}、拆退 {rp} 后新累计 {new_cum} 超出总针数。"
                    f"本次登记已拒收，累计仍为 {old_cum}。"
                )

            now = _now_iso()
            order["cumulative"] = new_cum
            order["total_stitched"] += st
            order["total_ripped"] += rp
            order["update_count"] += 1
            order["updated_at"] = now
            # 高频拆补按 EVENT_STRIDE 次一条汇总，保留最近 EVENT_RING_LIMIT 条；
            # 累计 / 总实绣 / 总拆退每次都完整落盘，仅明细做滚动压缩。
            pending = order.get("pending_event")
            if pending is None:
                pending = {"seq_start": order["update_count"], "seq_end": 0,
                           "at": now, "stitched": 0, "ripped": 0,
                           "cumulative_start": old_cum, "cumulative": 0}
                order["pending_event"] = pending
            pending["seq_end"] = order["update_count"]
            pending["at"] = now
            pending["stitched"] += st
            pending["ripped"] += rp
            pending["cumulative"] = new_cum
            if order["update_count"] - pending["seq_start"] + 1 >= EVENT_STRIDE:
                order.setdefault("events", []).append(pending)
                order["pending_event"] = None
                if len(order["events"]) > EVENT_RING_LIMIT:
                    del order["events"][:-EVENT_RING_LIMIT]
            if new_cum == total:
                order["status"] = STATUS_COMPLETED
                order["finished_at"] = now
            self._write_json(self._order_path(order_id), order)
            return self._order_view(order)

    def close_order(self, order_id: str) -> dict[str, Any]:
        """人工结单（停用）。已停用单不能重复结单。"""
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise NotFoundError(f"工单 {order_id} 不存在。")
            if order["status"] == STATUS_CLOSED:
                raise ConflictError(f"工单 {order_id} 已经是结单状态，不能重复结单。")
            now = _now_iso()
            order["status"] = STATUS_CLOSED
            order["closed_at"] = now
            order["updated_at"] = now
            self._write_json(self._order_path(order_id), order)
            return self._order_view(order)

    def order_repair(self, order_id: str) -> tuple[bytes, dict[str, Any]]:
        """为未完单生成补绣件，与原单文件页在同一累计值下的产物逐字节一致。"""
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise NotFoundError(f"工单 {order_id} 不存在。")
            if order["status"] != STATUS_ACTIVE:
                raise ConflictError(
                    f"工单 {order_id} 已{self._status_cn(order['status'])}，"
                    "不再提供补绣件下载。"
                )
            data = self._pattern_bytes(order["pattern_id"])
            return build_repair_bytes(data, order["cumulative"], order["filename"])

    @staticmethod
    def _status_cn(status: str) -> str:
        return {STATUS_ACTIVE: "未完", STATUS_COMPLETED: "绣满停用",
                STATUS_CLOSED: "结单停用"}.get(status, status)

    # ------------------------------------------------------------------ 快照
    @staticmethod
    def _frozen_order(view: dict[str, Any]) -> dict[str, Any]:
        """快照内的紧凑冻结工单：只留当刻状态与补绣重放必需字段。

        快照的职责是「查当刻各单 + 重放当刻补绣件」，因此保留累计、状态、
        下一针针号 / 色段与花样引用；事件明细等可变动历史不进快照。
        """
        return {
            "id": view["id"],
            "machine": view["machine"],
            "status": view["status"],
            "active": view["active"],
            "filename": view["filename"],
            "pattern_id": view["pattern_id"],
            "total_needles": view["total_needles"],
            "segment_count": view["segment_count"],
            "cumulative": view["cumulative"],
            "next_needle_no": view["next_needle_no"],
            "next_segment_no": view["next_segment_no"],
        }

    def create_snapshot(self, note: str | None = None) -> dict[str, Any]:
        """建交班快照：冻结当刻全部工单状态（快照不可变，永不被整理回收）。"""
        text = _clean_text(note, "note", NOTE_MAX_LEN, "")
        with self._lock:
            snapshot_id = self._next_id("snapshot", "SS")
            now = _now_iso()
            frozen_orders = [
                self._frozen_order(self._order_view(o))
                for o in sorted(self._orders.values(), key=lambda x: x["id"])
            ]
            snapshot = {
                "schema": SCHEMA_VERSION,
                "id": snapshot_id,
                "created_at": now,
                "note": text,
                "order_count": len(frozen_orders),
                "active_count": sum(1 for o in frozen_orders if o["active"]),
                "orders": frozen_orders,
            }
            self._write_json(self._snapshot_path(snapshot_id), snapshot)
            self._snapshots[snapshot_id] = snapshot
            return self._snapshot_view(snapshot)

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._snapshot_view(s)
                    for s in sorted(self._snapshots.values(), key=lambda x: x["id"])]

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        with self._lock:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                raise NotFoundError(f"交班快照 {snapshot_id} 不存在。")
            return self._snapshot_view(snap)

    @staticmethod
    def _snapshot_view(snap: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": snap["id"],
            "created_at": snap["created_at"],
            "note": snap.get("note", ""),
            "order_count": snap["order_count"],
            "active_count": snap["active_count"],
            "orders": snap["orders"],
        }

    def snapshot_repair(
        self, snapshot_id: str, order_id: str
    ) -> tuple[bytes, dict[str, Any]]:
        """按快照当刻累计为当刻未完单下补绣件；后续拆补 / 结单不影响结果。"""
        with self._lock:
            snap = self._snapshots.get(snapshot_id)
            if snap is None:
                raise NotFoundError(f"交班快照 {snapshot_id} 不存在。")
            frozen = next((o for o in snap["orders"] if o["id"] == order_id), None)
            if frozen is None:
                raise NotFoundError(
                    f"快照 {snapshot_id} 中没有工单 {order_id}（开单晚于该快照）。"
                )
            if not frozen["active"]:
                raise ConflictError(
                    f"工单 {order_id} 在快照 {snapshot_id} 当刻已"
                    f"{self._status_cn(frozen['status'])}，没有当刻补绣件。"
                )
            order = self._orders.get(order_id)
            pattern_id = order["pattern_id"] if order else frozen["pattern_id"]
            if pattern_id not in self._pattern_meta:
                raise NotFoundError(
                    f"工单 {order_id} 的花样已不在数据目录，无法重放补绣件。"
                )
            data = self._pattern_bytes(pattern_id)
            return build_repair_bytes(data, frozen["cumulative"], frozen["filename"])

    # ------------------------------------------------------------------ 整理
    def cleanup(self) -> dict[str, Any]:
        """在线整理：回收无引用花样与旧记录，全程持锁，并发读写不会读到中间态。

        可达花样 = 任意**未完单**（当前工单或任一快照冻结的未完单）补绣所需
        的花样。快照文件本身永不删除；已停用工单的旧更新记录被压缩回收。
        """
        with self._lock:
            compacted = 0

            # 1) 旧记录回收：停用单清空事件环与挂起汇总，未完单只留最近
            #    EVENT_RING_LIMIT 条汇总（累计等权威字段始终完整保留）。
            for order in self._orders.values():
                events = order.get("events", [])
                changed = False
                if order["status"] != STATUS_ACTIVE:
                    if events or order.get("pending_event") is not None:
                        order["events"] = []
                        order.pop("pending_event", None)
                        changed = True
                else:
                    if len(events) > EVENT_RING_LIMIT:
                        order["events"] = events[-EVENT_RING_LIMIT:]
                        changed = True
                if changed:
                    self._write_json(self._order_path(order["id"]), order)
                    compacted += 1

            # 2) 计算仍被需要的花样
            reachable: set[str] = set()
            for order in self._orders.values():
                if order["status"] == STATUS_ACTIVE:
                    reachable.add(order["pattern_id"])
            for snap in self._snapshots.values():
                for frozen in snap["orders"]:
                    if frozen["active"]:
                        reachable.add(frozen["pattern_id"])

            removed_patterns: list[str] = []
            for pid in list(self._pattern_meta):
                if pid in reachable:
                    continue
                for path in (self._pattern_blob_path(pid),
                             self._pattern_meta_path(pid)):
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                self._pattern_meta.pop(pid, None)
                removed_patterns.append(pid)
            # 回收临时大对象（历史解析文档等），补绣件可随时按不可变花样重放。
            gc.collect()

            # 3) 清理残留临时文件（正常流程不会有，防御性）
            tmp_removed = 0
            for tmp in self.root.rglob("*.tmp"):
                try:
                    tmp.unlink()
                    tmp_removed += 1
                except OSError:
                    pass

            stats = self.stats()
            stats.update({
                "compacted_orders": compacted,
                "removed_patterns": removed_patterns,
                "removed_pattern_count": len(removed_patterns),
                "tmp_removed": tmp_removed,
            })
            return stats

    # ------------------------------------------------------------------ 统计
    def stats(self) -> dict[str, Any]:
        """数据目录占用与实体计数（压力验收 / 运维观察用）。"""
        with self._lock:
            total_bytes = 0
            file_count = 0
            for dirpath, _dirs, files in os.walk(self.root):
                for name in files:
                    try:
                        total_bytes += (Path(dirpath) / name).stat().st_size
                        file_count += 1
                    except OSError:
                        pass
            by_status = {STATUS_ACTIVE: 0, STATUS_COMPLETED: 0, STATUS_CLOSED: 0}
            for order in self._orders.values():
                by_status[order["status"]] = by_status.get(order["status"], 0) + 1
            return {
                "data_dir": str(self.root),
                "total_bytes": total_bytes,
                "total_bytes_mib": round(total_bytes / (1024 * 1024), 4),
                "file_count": file_count,
                "orders": len(self._orders),
                "orders_by_status": by_status,
                "snapshots": len(self._snapshots),
                "patterns": len(self._pattern_meta),
            }
