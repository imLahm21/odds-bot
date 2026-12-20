"""置信度研究存档（docs/置信度评分与决策可靠性改造计划.md）。

P0：不可变原稿存档与赛果存取，在线（bot）与离线（scripts）共用。
- 每份定稿保存为 records/<record_id>.json，信封 {schema, report_sha256, context, report}；
  record_id = 整个信封规范 JSON 的 SHA-256，文件内容就是这段规范 JSON，可随时复核。
- 先写同目录临时文件，再不覆盖地发布；同名同内容计为重复，同名不同内容报冲突，绝不覆盖。
- 研究数据只记录，不参与任何选项、概率、k 或金额计算。

本模块只用标准库，不从 bot 导入 scripts。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

RECORD_SCHEMA = "confidence_record/1"
RESULT_SCHEMA = "confidence_result/1"


class StoreError(Exception):
    """研究目录里出现同名不同内容等不可自动处理的情况。"""


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def report_sha256(report: str) -> str:
    """原稿摘要。旧文件按原始字节解码（保留 BOM 与换行），故与原始字节的摘要相同。"""
    return sha256_hex(report.encode("utf-8"))


def envelope(report: str, context: dict) -> dict:
    return {"schema": RECORD_SCHEMA, "report_sha256": report_sha256(report),
            "context": dict(context), "report": report}


def record_bytes(env: dict) -> bytes:
    return canonical_json(env).encode("utf-8")


def _same(path: Path, data: bytes) -> str:
    if path.read_bytes() == data:
        return "duplicate"
    raise StoreError(f"同名文件内容不同，拒绝覆盖：{path.name}")


def write_once(path: Path, data: bytes) -> str:
    """不覆盖写入：返回 new / duplicate；同名不同内容抛 StoreError。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return _same(path, data)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)                    # 目标已存在时失败，不会覆盖
        except FileExistsError:
            return _same(path, data)
        except OSError:                           # 文件系统不支持硬链接
            if path.exists():
                return _same(path, data)
            os.replace(tmp, path)
            tmp = ""
        return "new"
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def save_record(store: str | Path, *, report: str, context: dict) -> tuple[str, str]:
    """保存一份原稿与上下文，返回 (record_id, new|duplicate)。"""
    if not isinstance(report, str):
        raise TypeError("report 必须是 str")
    data = record_bytes(envelope(report, context))
    record_id = sha256_hex(data)
    status = write_once(Path(store) / "records" / f"{record_id}.json", data)
    return record_id, status


def read_record(path: str | Path) -> tuple[dict | None, str]:
    """读取并核对一条记录：返回 (信封, ok|unreadable|bad_schema|record_id_mismatch|report_sha_mismatch)。"""
    path = Path(path)
    try:
        data = path.read_bytes()
        env = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, "unreadable"
    if (not isinstance(env, dict) or env.get("schema") != RECORD_SCHEMA
            or not isinstance(env.get("report"), str) or not isinstance(env.get("context"), dict)):
        return None, "bad_schema"
    if sha256_hex(data) != path.stem:
        return None, "record_id_mismatch"
    if report_sha256(env["report"]) != env.get("report_sha256"):
        return None, "report_sha_mismatch"
    return env, "ok"


def iter_records(store: str | Path) -> Iterator[tuple[str, dict | None, str]]:
    """按 record_id 排序逐条读取并核对：(record_id, 信封或 None, 状态)。"""
    folder = Path(store) / "records"
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.json")):
        env, status = read_record(path)
        yield path.stem, env, status


# ─── 常规时间赛果（results/<fixture_id>.json）──────────────────────────────────
RESULT_FIELDS = ("id", "status", "home", "away", "ft_home", "ft_away", "source")


def result_path(store: str | Path, fixture_id: int) -> Path:
    return Path(store) / "results" / f"{int(fixture_id)}.json"


def save_result(store: str | Path, rec: dict) -> str:
    """保存一条已核对的赛果（{id,status,home,away,ft_home,ft_away,source}），不覆盖已有文件。"""
    body = {"schema": RESULT_SCHEMA, **{k: rec.get(k) for k in RESULT_FIELDS}}
    return write_once(result_path(store, rec["id"]), (canonical_json(body) + "\n").encode("utf-8"))


def load_result(store: str | Path, fixture_id: int) -> dict | None:
    path = result_path(store, fixture_id)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or body.get("schema") != RESULT_SCHEMA or body.get("id") != int(fixture_id):
        return None
    return {k: body.get(k) for k in RESULT_FIELDS}
