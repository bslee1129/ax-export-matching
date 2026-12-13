# -*- coding: utf-8 -*-
"""공고 DB (SQLite, 표준 라이브러리만 사용)

테이블
  notices   : 공고 1건 = 1행. 표준화된 메타데이터(분야·대상·금액·기한·신청방법)와 근거 문장 JSON
  documents : 첨부파일별 추출 텍스트
  chunks    : 검색(RAG)용 문단 조각 — 공고 원문 근거 인용에 사용
  profiles  : 기업 프로필
  runs      : 수집 실행 이력
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("AX_DATA_DIR") or (BASE_DIR / "data"))
DB_PATH = DATA_DIR / "ax_notices.db"
DB_GZ = DATA_DIR / "ax_notices.db.gz"      # PC 업로드용 압축본 (GitHub API 파일 크기 제한 때문에 압축해서 올림)
FILES_DIR = DATA_DIR / "files"

SCHEMA = """
CREATE TABLE IF NOT EXISTS notices (
    project_no     TEXT PRIMARY KEY,
    source         TEXT,           -- 수집 출처 (jexport 등)
    title          TEXT,
    subtitle       TEXT,
    region         TEXT,
    status         TEXT,           -- 접수중 / 접수마감 / 사업종료 ...
    notice_period  TEXT,
    receipt_start  TEXT,
    receipt_end    TEXT,
    early_close    INTEGER DEFAULT 0,
    detail_url     TEXT,
    fields_json    TEXT,           -- 지원분야 [{field, score, evidence}]
    target_json    TEXT,           -- 지원대상 조건 {industries, company_types, regions, excludes, ...}
    amount_json    TEXT,           -- {max_manwon, rate, evidence}
    apply_json     TEXT,           -- {methods, emails, phones, contact, lines}
    sections_json  TEXT,           -- 상세페이지 원문 섹션
    summary        TEXT,
    attachments_json TEXT,
    first_seen     TEXT,
    last_seen      TEXT,
    analyzed_at    TEXT,
    dup_of         TEXT,           -- 다른 사이트의 같은 공고면 대표 공고번호 (ax_dedup)
    dup_reason     TEXT
);
CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_no  TEXT,
    file_name   TEXT,
    file_path   TEXT,
    text        TEXT,
    n_tables    INTEGER,
    UNIQUE(project_no, file_name)
);
CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_no  TEXT,
    source      TEXT,              -- '상세페이지' 또는 첨부파일명
    seq         INTEGER,
    heading     TEXT,
    text        TEXT
);
CREATE INDEX IF NOT EXISTS idx_chunks_pn ON chunks(project_no);
CREATE TABLE IF NOT EXISTS profiles (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT,
    data_json   TEXT,
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT,
    finished_at TEXT,
    n_list      INTEGER,
    n_new       INTEGER,
    n_analyzed  INTEGER,
    log         TEXT
);
"""


def _last_run(path: Path) -> str:
    """DB 안의 마지막 수집 시각 (어느 쪽이 더 최신인지 비교용)"""
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return c.execute("SELECT MAX(started_at) FROM runs").fetchone()[0] or ""
        finally:
            c.close()
    except Exception:
        return ""


_RESTORED = False


def restore_latest(db: Path = DB_PATH, gz: Path = DB_GZ) -> bool:
    """GitHub 에는 공고 DB 가 두 형태로 있을 수 있음
       - ax_notices.db    : 서버 자동 수집(GitHub Actions)이 올린 것
       - ax_notices.db.gz : PC 수집이 압축해서 올린 것
    둘 중 마지막 수집이 더 최근인 쪽을 ax_notices.db 로 사용 (PC·서버 수집 결과가 서로 덮어쓰지 않게)"""
    import gzip
    import shutil
    gz, db = Path(gz), Path(db)
    if not gz.exists():
        return False
    tmp = db.with_name(db.name + ".from-gz")
    try:
        with gzip.open(gz, "rb") as f, open(tmp, "wb") as o:
            shutil.copyfileobj(f, o)
        if _last_run(tmp) > _last_run(db):
            os.replace(tmp, db)
            return True
    except Exception:
        pass
    finally:
        if tmp.exists():
            tmp.unlink()
    return False


def write_gz(db: Path = DB_PATH, gz: Path = DB_GZ) -> Path:
    """공고 DB 압축본 만들기 (GitHub 업로드용)"""
    import gzip
    import shutil
    with open(db, "rb") as f, open(gz, "wb") as raw, \
            gzip.GzipFile(filename="ax_notices.db", mode="wb", fileobj=raw, mtime=0) as o:
        shutil.copyfileobj(f, o)
    return Path(gz)


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    global _RESTORED
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    if not _RESTORED and Path(path) == DB_PATH:    # 프로그램마다 처음 한 번: 압축본이 더 최신이면 그것으로
        _RESTORED = True
        restore_latest()
    con = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(notices)")}
    for c in ("dup_of", "dup_reason"):          # 예전 DB 호환
        if c not in cols:
            con.execute(f"ALTER TABLE notices ADD COLUMN {c} TEXT")
    return con


@contextmanager
def session(path: Path | str = DB_PATH):
    con = connect(path)
    try:
        yield con
        con.commit()
    finally:
        con.close()


JSON_COLS = ("fields_json", "target_json", "amount_json", "apply_json", "sections_json", "attachments_json")


def row_to_notice(r: sqlite3.Row) -> dict:
    d = dict(r)
    for c in JSON_COLS:
        d[c[:-5]] = json.loads(d.pop(c) or "null")
    return d


def _also(con, out: list[dict]):
    """대표 공고에 '다른 게시처'(같은 공고의 다른 사이트 게시) 목록 붙이기"""
    by = {}
    for r in con.execute("SELECT project_no, source, title, detail_url, dup_of, dup_reason FROM notices WHERE dup_of IS NOT NULL"):
        by.setdefault(r["dup_of"], []).append({"project_no": r["project_no"], "source": r["source"], "title": r["title"],
                                                "detail_url": r["detail_url"], "reason": r["dup_reason"]})
    for n in out:
        n["also"] = by.get(n["project_no"], [])


def get_notices(con, status: str | None = None, include_dups: bool = False) -> list[dict]:
    """공고 목록. 기본은 사이트 간 중복을 뺀 대표 공고만(추천·알림용), include_dups=True 면 전부"""
    q, args = "SELECT * FROM notices", []
    where = []
    if status and status not in ("전체", "all"):
        where.append("status LIKE ?")
        args.append(f"%{status}%")
    if not include_dups:
        where.append("dup_of IS NULL")
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY (receipt_end IS NULL), receipt_end"
    out = [row_to_notice(r) for r in con.execute(q, args)]
    _also(con, out)
    import ax_meta
    for n in out:   # 신청방법이 비어 있으면 공고문(한글파일) 내용으로 보완
        if (n.get("apply") or {}).get("methods", ["공고문 참조"]) == ["공고문 참조"]:
            docs = [r[0] or "" for r in con.execute(
                "SELECT text FROM documents WHERE project_no=? AND lower(file_name) NOT LIKE '%.xls%'", (n["project_no"],))]
            main_doc = "\n".join(docs)
            n["apply"] = ax_meta.enrich_apply(n.get("apply") or {}, ax_meta.doc_sections(main_doc), main_doc)
    return out


def get_notice(con, project_no: str) -> dict | None:
    r = con.execute("SELECT * FROM notices WHERE project_no=?", (project_no,)).fetchone()
    if not r:
        return None
    d = row_to_notice(r)
    _also(con, [d])
    rows = [dict(x) for x in con.execute(
        "SELECT id, file_name, file_path, n_tables, text FROM documents WHERE project_no=?", (project_no,))]
    d["documents"] = [{**{k: v for k, v in r.items() if k != "text"}, "n_chars": len(r["text"] or "")} for r in rows]
    # 공고문(한글파일) 항목별 주요 내용 + 신청방법 보완
    import ax_meta
    main_doc = "\n".join(r["text"] or "" for r in rows if not r["file_name"].lower().endswith((".xlsx", ".xlsm")))
    d["doc_sections"] = ax_meta.doc_sections(main_doc)
    d["apply"] = ax_meta.enrich_apply(d.get("apply") or {}, d["doc_sections"], main_doc)
    return d


def upsert_notice(con, n: dict, now: str):
    old = con.execute("SELECT first_seen FROM notices WHERE project_no=?", (n["project_no"],)).fetchone()
    first_seen = old["first_seen"] if old else now
    cols = ["project_no", "source", "title", "subtitle", "region", "status", "notice_period", "receipt_start",
            "receipt_end", "early_close", "detail_url", "summary", "analyzed_at"]
    vals = [n.get(c) for c in cols]
    for c in JSON_COLS:
        cols.append(c)
        vals.append(json.dumps(n.get(c[:-5]), ensure_ascii=False))
    cols += ["first_seen", "last_seen"]
    vals += [first_seen, now]
    ph = ",".join("?" * len(cols))
    upd = ",".join(f"{c}=excluded.{c}" for c in cols if c not in ("project_no", "first_seen"))
    con.execute(f"INSERT INTO notices ({','.join(cols)}) VALUES ({ph}) "
                f"ON CONFLICT(project_no) DO UPDATE SET {upd}", vals)
    return old is None


def update_status(con, project_no: str, status: str, period: str, now: str):
    con.execute("UPDATE notices SET status=?, last_seen=? WHERE project_no=?", (status, now, project_no))


def replace_documents(con, project_no: str, docs: list[dict], chunks: list[dict]):
    con.execute("DELETE FROM documents WHERE project_no=?", (project_no,))
    con.execute("DELETE FROM chunks WHERE project_no=?", (project_no,))
    con.executemany("INSERT INTO documents (project_no, file_name, file_path, text, n_tables) VALUES (?,?,?,?,?)",
                    [(project_no, d["file_name"], d["file_path"], d["text"], d["n_tables"]) for d in docs])
    con.executemany("INSERT INTO chunks (project_no, source, seq, heading, text) VALUES (?,?,?,?,?)",
                    [(project_no, c["source"], c["seq"], c["heading"], c["text"]) for c in chunks])


def all_chunks(con, project_no: str | None = None) -> list[dict]:
    if project_no:
        rows = con.execute("SELECT * FROM chunks WHERE project_no=? ORDER BY seq", (project_no,))
    else:
        rows = con.execute("SELECT * FROM chunks")
    return [dict(r) for r in rows]


# ── 기업 프로필
def list_profiles(con) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM profiles ORDER BY id"):
        d = json.loads(r["data_json"])
        d["id"], d["updated_at"] = r["id"], r["updated_at"]
        import ax_meta
        d["industries"] = ax_meta.normalize_industries(d.get("industries") or [])     # 예전 업종값 → 7분류
        out.append(d)
    return out


def save_profile(con, p: dict, now: str) -> int:
    data = {k: v for k, v in p.items() if k not in ("id", "updated_at")}
    if p.get("id"):
        con.execute("UPDATE profiles SET name=?, data_json=?, updated_at=? WHERE id=?",
                    (p.get("name", ""), json.dumps(data, ensure_ascii=False), now, int(p["id"])))
        return int(p["id"])
    cur = con.execute("INSERT INTO profiles (name, data_json, updated_at) VALUES (?,?,?)",
                      (p.get("name", ""), json.dumps(data, ensure_ascii=False), now))
    return cur.lastrowid


def delete_profile(con, pid: int):
    con.execute("DELETE FROM profiles WHERE id=?", (pid,))


def last_run(con) -> dict | None:
    r = con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None
