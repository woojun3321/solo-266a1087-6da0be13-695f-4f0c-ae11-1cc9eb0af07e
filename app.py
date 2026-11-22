"""计时毯分圈核对系统（Flask + SQLite）。

用途：同一枚芯片过计时毯可能被连读几次，备用机的读数也会晚到。本系统按
"每圈取一条读数、圈时落在有效范围、第一圈从起跑时刻算起"的规则，逐圈列出
能组成完整分圈的候选读数，供裁判确认；成绩组在分圈唯一时按参赛号下载分圈 CSV。
"""

import csv
import io
import os
import re
import sqlite3

from flask import (Flask, Response, abort, current_app, flash, g, redirect,
                   render_template, request, url_for)

from core import (compute_candidate_times, count_splits, first_split,
                  group_by_timestamp)
from timeutil import fmt_dur, fmt_ts, parse_duration_ms, parse_time_ms

# 核对页时刻组内分页：每页读数条数
READING_PAGE_SIZE = 20

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DATABASE = os.environ.get("DATABASE") or os.path.join(BASE_DIR, "data", "laps.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS races (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    lap_count   INTEGER NOT NULL CHECK (lap_count >= 1),
    min_lap_ms  INTEGER NOT NULL CHECK (min_lap_ms >= 1),
    max_lap_ms  INTEGER NOT NULL CHECK (max_lap_ms >= min_lap_ms),
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS participants (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id  INTEGER NOT NULL REFERENCES races(id) ON DELETE CASCADE,
    bib      TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    UNIQUE (race_id, bib)
);
CREATE TABLE IF NOT EXISTS uploads (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id     INTEGER NOT NULL REFERENCES races(id) ON DELETE CASCADE,
    filename    TEXT,
    uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    inserted    INTEGER NOT NULL DEFAULT 0,
    duplicates  INTEGER NOT NULL DEFAULT 0,
    unknown_bib INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id     INTEGER NOT NULL REFERENCES races(id) ON DELETE CASCADE,
    upload_id   INTEGER REFERENCES uploads(id) ON DELETE SET NULL,
    reading_uid TEXT NOT NULL,
    bib         TEXT NOT NULL,
    cross_ms    INTEGER NOT NULL,
    UNIQUE (race_id, reading_uid)
);
CREATE INDEX IF NOT EXISTS idx_readings_bib ON readings(race_id, bib, cross_ms);
CREATE TABLE IF NOT EXISTS confirmations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    race_id      INTEGER NOT NULL REFERENCES races(id) ON DELETE CASCADE,
    bib          TEXT NOT NULL,
    lap_no       INTEGER NOT NULL,
    reading_id   INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    confirmed_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (race_id, bib, lap_no)
);
"""

BIB_RE = re.compile(r"^[\w-]{1,32}$", re.UNICODE)
CSV_HEADER_NAMES = {"reading_uid", "uid", "reading_id", "read_no", "id", "读数号"}


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"], isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        # WAL：读请求持有一致性快照期间，其它线程/进程的补报写入仍可提交
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def get_race_or_404(db, rid):
    race = db.execute("SELECT * FROM races WHERE id = ?", (rid,)).fetchone()
    if race is None:
        abort(404)
    return race


def get_participant_or_404(db, rid, bib):
    part = db.execute(
        "SELECT * FROM participants WHERE race_id = ? AND bib = ?", (rid, bib)
    ).fetchone()
    if part is None:
        abort(404)
    return part


def build_state(db, race, part):
    """读取某参赛号的读数与确认记录，按过线时刻归组计算每圈候选时刻、
    完整分圈数量（同刻不同读数号任选算作不同分圈）与唯一分圈。"""
    bib = part["bib"]
    rows = db.execute(
        "SELECT id, reading_uid, cross_ms, upload_id FROM readings "
        "WHERE race_id = ? AND bib = ? ORDER BY cross_ms, id",
        (race["id"], bib),
    ).fetchall()
    times, groups = group_by_timestamp(rows)
    tidx_by_id, rowidx_by_id = {}, {}
    for tidx, idxs in enumerate(groups):
        for i in idxs:
            tidx_by_id[rows[i]["id"]] = tidx
            rowidx_by_id[rows[i]["id"]] = i

    # 已确认圈次 → (时刻下标, 读数行)；同圈只采用所选读数，组内权重按 1 计。
    # 注意：sqlite3.Row 按值比较，同刻不同读数号会判等，因此一律以 id 映射。
    confirmed_tidx, confirmed_reading = {}, {}
    for c in db.execute(
        "SELECT lap_no, reading_id FROM confirmations WHERE race_id = ? AND bib = ?",
        (race["id"], bib),
    ):
        rid = c["reading_id"]
        if rid in tidx_by_id:
            confirmed_tidx[c["lap_no"]] = tidx_by_id[rid]
            confirmed_reading[c["lap_no"]] = rows[rowidx_by_id[rid]]

    candidates, ok = compute_candidate_times(
        times, part["start_ms"], race["lap_count"],
        race["min_lap_ms"], race["max_lap_ms"], confirmed_tidx,
    )
    # 每个时刻组可任选的读数条数；已确认圈所在组对该圈只算 1 条
    group_sizes = [len(g) for g in groups]
    count = (
        count_splits(candidates, times, group_sizes, part["start_ms"],
                     race["lap_count"], race["min_lap_ms"], race["max_lap_ms"],
                     confirmed_laps=confirmed_tidx.keys(), cap=2)
        if ok else 0
    )
    # 唯一分圈：时刻序列唯一，且每个时刻组在对应圈都只有 1 条可选读数
    split_tidx = (
        first_split(candidates, times, part["start_ms"], race["lap_count"],
                    race["min_lap_ms"], race["max_lap_ms"])
        if count == 1 else None
    )
    split = None
    if split_tidx is not None:
        split = []
        for lap_no, tidx in enumerate(split_tidx, 1):
            if lap_no in confirmed_reading:
                # 已确认圈只采用所选读数（同刻其它读数不进入分圈）
                split.append(rowidx_by_id[confirmed_reading[lap_no]["id"]])
            else:
                split.append(groups[tidx][0])
    return {
        "rows": rows, "times": times, "groups": groups,
        "tidx_by_id": tidx_by_id, "confirmed_tidx": confirmed_tidx,
        "confirmed_reading": confirmed_reading,
        "candidate_tidx": candidates, "count": count, "split": split,
    }


def parse_readings_csv(text):
    """解析过线 CSV，返回 (rows, errors)。rows 为 (读数号, 参赛号, 过线毫秒)。"""
    rows, errors = [], []
    for lineno, row in enumerate(csv.reader(io.StringIO(text)), 1):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) < 3:
            errors.append(f"第{lineno}行：字段不足（需要 读数号,参赛号,过线时刻）")
            continue
        uid, bib, raw_t = row[0].strip(), row[1].strip(), row[2].strip()
        if lineno == 1 and uid.lower() in CSV_HEADER_NAMES:
            continue  # 表头
        try:
            ms = parse_time_ms(raw_t)
        except ValueError:
            if lineno == 1:
                continue  # 无法解析时刻的首行视为表头
            errors.append(f"第{lineno}行：过线时刻无法解析：{raw_t!r}")
            continue
        if not uid or not bib:
            errors.append(f"第{lineno}行：读数号或参赛号为空")
            continue
        rows.append((uid, bib, ms))
    return rows, errors


def validate_race_params(name, lap_count, min_lap, max_lap):
    errors = []
    if not name:
        errors.append("比赛名称不能为空。")
    if not (1 <= lap_count <= 500):
        errors.append("圈数须在 1–500 之间。")
    if min_lap < 1:
        errors.append("最短圈时须为正数。")
    if max_lap < min_lap:
        errors.append("最长圈时不得小于最短圈时。")
    return errors


def create_app(config=None):
    app = Flask(__name__)
    app.config["DATABASE"] = DEFAULT_DATABASE
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-key")
    if config:
        app.config.update(config)

    db_dir = os.path.dirname(app.config["DATABASE"])
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    app.add_template_filter(fmt_ts, "ts")
    app.add_template_filter(fmt_dur, "dur")

    @app.before_request
    def begin_read_snapshot():
        """每个请求先开启一个读事务，使本次核对/下载看到的分组、确认与读数
        始终来自同一份已提交数据（SQLite 事务内为一致性快照）。写路由会在
        自己的 BEGIN IMMEDIATE 前回滚该快照事务。"""
        if request.method == "GET":
            get_db().execute("BEGIN")
            g.read_snapshot = True

    @app.teardown_appcontext
    def close_db(exc):
        db = g.pop("db", None)
        if db is not None:
            if g.pop("read_snapshot", False):
                # 结束只读快照（正常提交或异常回滚都不会写入任何内容）
                db.execute("ROLLBACK" if exc else "COMMIT")
            db.close()

    with app.app_context():
        get_db().executescript(SCHEMA)

    # ---------------- 比赛 ----------------

    @app.get("/")
    def index():
        db = get_db()
        races = db.execute(
            "SELECT r.*, (SELECT COUNT(*) FROM participants p WHERE p.race_id = r.id) "
            "AS n_participants FROM races r ORDER BY r.id DESC"
        ).fetchall()
        return render_template("index.html", races=races)

    @app.route("/races/new", methods=["GET", "POST"])
    def race_new():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            try:
                lap_count = int(request.form.get("lap_count", ""))
                min_lap = parse_duration_ms(request.form.get("min_lap", ""))
                max_lap = parse_duration_ms(request.form.get("max_lap", ""))
            except ValueError as e:
                flash(f"输入有误：{e}", "error")
                return render_template("race_new.html"), 400
            errors = validate_race_params(name, lap_count, min_lap, max_lap)
            if errors:
                for e in errors:
                    flash(e, "error")
                return render_template("race_new.html"), 400
            db = get_db()
            cur = db.execute(
                "INSERT INTO races (name, lap_count, min_lap_ms, max_lap_ms) VALUES (?,?,?,?)",
                (name, lap_count, min_lap, max_lap),
            )
            flash("比赛已创建，请登记参赛号与起跑时刻。", "success")
            return redirect(url_for("participants", rid=cur.lastrowid))
        return render_template("race_new.html")

    @app.get("/races/<int:rid>")
    def race_detail(rid):
        db = get_db()
        race = get_race_or_404(db, rid)
        parts = db.execute(
            "SELECT * FROM participants WHERE race_id = ? ORDER BY bib", (rid,)
        ).fetchall()
        statuses = []
        for p in parts:
            st = build_state(db, race, p)
            confirmed_count = db.execute(
                "SELECT COUNT(*) AS c FROM confirmations WHERE race_id = ? AND bib = ?",
                (rid, p["bib"]),
            ).fetchone()["c"]
            statuses.append({"part": p, "count": st["count"], "confirmed": confirmed_count})
        uploads = db.execute(
            "SELECT * FROM uploads WHERE race_id = ? ORDER BY id DESC", (rid,)
        ).fetchall()
        unknown = db.execute(
            "SELECT DISTINCT bib FROM readings WHERE race_id = ? AND bib NOT IN "
            "(SELECT bib FROM participants WHERE race_id = ?) ORDER BY bib",
            (rid, rid),
        ).fetchall()
        return render_template(
            "race_detail.html", race=race, statuses=statuses, uploads=uploads,
            unknown_bibs=[u["bib"] for u in unknown],
        )

    @app.route("/races/<int:rid>/edit", methods=["GET", "POST"])
    def race_edit(rid):
        db = get_db()
        race = get_race_or_404(db, rid)
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            try:
                lap_count = int(request.form.get("lap_count", ""))
                min_lap = parse_duration_ms(request.form.get("min_lap", ""))
                max_lap = parse_duration_ms(request.form.get("max_lap", ""))
            except ValueError as e:
                flash(f"输入有误：{e}", "error")
                return render_template("race_edit.html", race=race), 400
            errors = validate_race_params(name, lap_count, min_lap, max_lap)
            max_confirmed = db.execute(
                "SELECT MAX(lap_no) AS m FROM confirmations WHERE race_id = ?", (rid,)
            ).fetchone()["m"]
            if max_confirmed is not None and lap_count < max_confirmed:
                errors.append(f"已有第 {max_confirmed} 圈的确认记录，圈数不能小于该值。")
            if errors:
                for e in errors:
                    flash(e, "error")
                return render_template("race_edit.html", race=race), 400
            db.execute(
                "UPDATE races SET name = ?, lap_count = ?, min_lap_ms = ?, max_lap_ms = ? "
                "WHERE id = ?",
                (name, lap_count, min_lap, max_lap, rid),
            )
            flash("比赛参数已更新。注意：已有确认不会自动重新校验，如有矛盾请在核对页撤销后重新确认。", "success")
            return redirect(url_for("race_detail", rid=rid))
        return render_template("race_edit.html", race=race)

    @app.post("/races/<int:rid>/delete")
    def race_delete(rid):
        db = get_db()
        db.execute("DELETE FROM races WHERE id = ?", (rid,))
        flash("比赛已删除。", "info")
        return redirect(url_for("index"))

    # ---------------- 参赛号 ----------------

    @app.get("/races/<int:rid>/participants")
    def participants(rid):
        db = get_db()
        race = get_race_or_404(db, rid)
        parts = db.execute(
            "SELECT * FROM participants WHERE race_id = ? ORDER BY bib", (rid,)
        ).fetchall()
        return render_template("participants.html", race=race, parts=parts)

    @app.post("/races/<int:rid>/participants/add")
    def participant_add(rid):
        db = get_db()
        get_race_or_404(db, rid)
        bib = request.form.get("bib", "").strip()
        try:
            start = parse_time_ms(request.form.get("start", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("participants", rid=rid))
        if not BIB_RE.match(bib):
            flash("参赛号格式不正确（1–32 个字符，仅限字母/数字/汉字/_/-）。", "error")
            return redirect(url_for("participants", rid=rid))
        try:
            db.execute(
                "INSERT INTO participants (race_id, bib, start_ms) VALUES (?,?,?)",
                (rid, bib, start),
            )
            flash(f"已登记参赛号 {bib}。", "success")
        except sqlite3.IntegrityError:
            flash(f"参赛号 {bib} 已存在。", "error")
        return redirect(url_for("participants", rid=rid))

    @app.post("/races/<int:rid>/participants/bulk")
    def participants_bulk(rid):
        db = get_db()
        get_race_or_404(db, rid)
        text = request.form.get("bulk", "")
        added = dup = 0
        errors = []
        for lineno, row in enumerate(csv.reader(io.StringIO(text)), 1):
            if not row or all(not c.strip() for c in row):
                continue
            if len(row) < 2:
                errors.append(f"第{lineno}行：需要 “参赛号,起跑时刻”")
                continue
            bib = row[0].strip()
            try:
                start = parse_time_ms(row[1])
            except ValueError:
                errors.append(f"第{lineno}行：起跑时刻无法解析：{row[1].strip()!r}")
                continue
            if not BIB_RE.match(bib):
                errors.append(f"第{lineno}行：参赛号格式不正确：{bib!r}")
                continue
            cur = db.execute(
                "INSERT OR IGNORE INTO participants (race_id, bib, start_ms) VALUES (?,?,?)",
                (rid, bib, start),
            )
            if cur.rowcount:
                added += 1
            else:
                dup += 1
        flash(f"批量登记完成：新增 {added}，重复跳过 {dup}。",
              "success" if not errors else "info")
        for e in errors[:10]:
            flash(e, "error")
        return redirect(url_for("participants", rid=rid))

    @app.post("/races/<int:rid>/participants/<int:pid>/edit")
    def participant_edit(rid, pid):
        db = get_db()
        p = db.execute(
            "SELECT * FROM participants WHERE id = ? AND race_id = ?", (pid, rid)
        ).fetchone()
        if p is None:
            abort(404)
        try:
            start = parse_time_ms(request.form.get("start", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("participants", rid=rid))
        db.execute("UPDATE participants SET start_ms = ? WHERE id = ?", (start, pid))
        flash(f"参赛号 {p['bib']} 的起跑时刻已更新。已有确认不会自动重新校验。", "success")
        return redirect(url_for("participants", rid=rid))

    @app.post("/races/<int:rid>/participants/<int:pid>/delete")
    def participant_delete(rid, pid):
        db = get_db()
        p = db.execute(
            "SELECT * FROM participants WHERE id = ? AND race_id = ?", (pid, rid)
        ).fetchone()
        if p is None:
            abort(404)
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("DELETE FROM confirmations WHERE race_id = ? AND bib = ?",
                       (rid, p["bib"]))
            db.execute("DELETE FROM participants WHERE id = ?", (pid,))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        flash(f"参赛号 {p['bib']} 已删除（其读数保留，视为未登记号码）。", "info")
        return redirect(url_for("participants", rid=rid))

    # ---------------- 过线 CSV 上传 ----------------

    @app.get("/races/<int:rid>/upload")
    def upload(rid):
        db = get_db()
        race = get_race_or_404(db, rid)
        uploads = db.execute(
            "SELECT * FROM uploads WHERE race_id = ? ORDER BY id DESC", (rid,)
        ).fetchall()
        return render_template("upload.html", race=race, uploads=uploads)

    @app.post("/races/<int:rid>/upload")
    def upload_post(rid):
        db = get_db()
        get_race_or_404(db, rid)
        text, filename = "", None
        f = request.files.get("file")
        if f and f.filename:
            filename = f.filename
            text = f.read().decode("utf-8-sig", errors="replace")
        elif request.form.get("paste", "").strip():
            filename = "(粘贴)"
            text = request.form["paste"]
        if not text.strip():
            flash("未提供 CSV 内容。", "error")
            return redirect(url_for("upload", rid=rid))
        rows, errors = parse_readings_csv(text)
        known = {r["bib"] for r in
                 db.execute("SELECT bib FROM participants WHERE race_id = ?", (rid,))}
        inserted = dup = unknown = 0
        db.execute("BEGIN IMMEDIATE")
        try:
            cur = db.execute(
                "INSERT INTO uploads (race_id, filename) VALUES (?,?)", (rid, filename))
            upload_id = cur.lastrowid
            for uid, bib, ms in rows:
                cur = db.execute(
                    "INSERT OR IGNORE INTO readings "
                    "(race_id, upload_id, reading_uid, bib, cross_ms) VALUES (?,?,?,?,?)",
                    (rid, upload_id, uid, bib, ms),
                )
                if cur.rowcount:
                    inserted += 1
                    if bib not in known:
                        unknown += 1
                else:
                    dup += 1
            db.execute(
                "UPDATE uploads SET inserted = ?, duplicates = ?, unknown_bib = ? WHERE id = ?",
                (inserted, dup, unknown, upload_id),
            )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        flash(f"批次 #{upload_id} 导入完成：新增 {inserted} 条，重复 {dup} 条，"
              f"未登记参赛号 {unknown} 条。", "success")
        for e in errors[:10]:
            flash(e, "error")
        return redirect(url_for("upload", rid=rid))

    # ---------------- 逐圈核对 ----------------

    @app.get("/races/<int:rid>/bibs/<bib>/review")
    def review(rid, bib):
        db = get_db()
        race = get_race_or_404(db, rid)
        part = get_participant_or_404(db, rid, bib)
        state = build_state(db, race, part)
        rows, groups, times = state["rows"], state["groups"], state["times"]
        confirmed_tidx = state["confirmed_tidx"]
        confirmed_reading = state["confirmed_reading"]
        candidate_tidx = state["candidate_tidx"]

        upload_names = {
            u["id"]: u["filename"]
            for u in db.execute("SELECT id, filename FROM uploads WHERE race_id = ?",
                                (rid,))
        }

        def page_arg(name):
            try:
                return max(1, int(request.args.get(name, 1)))
            except (TypeError, ValueError):
                return 1

        def review_url(**changes):
            args = request.args.to_dict()
            for k, v in changes.items():
                if v is None:
                    args.pop(k, None)
                else:
                    args[k] = str(v)
            return url_for("review", rid=rid, bib=bib, **args)

        def reading_pager(total, page, **keep):
            pages = max(1, (total + READING_PAGE_SIZE - 1) // READING_PAGE_SIZE)
            page = min(max(1, page), pages)
            start = (page - 1) * READING_PAGE_SIZE
            return {
                "page": page, "pages": pages, "total": total,
                "items": range(start, min(start + READING_PAGE_SIZE, total)),
                "prev_url": review_url(page=page - 1, **keep) if page > 1 else None,
                "next_url": review_url(page=page + 1, **keep) if page < pages else None,
            }

        # 候选时刻分组：?lap=圈次&t=时刻，展开该圈该时刻；?page=组内读数分页
        open_lap = page_arg("lap")
        try:
            open_ts = int(request.args.get("t", ""))
        except (TypeError, ValueError):
            open_ts = None

        laps = []
        for no in range(1, race["lap_count"] + 1):
            if no == 1:
                prev_ms = part["start_ms"]
            elif no - 1 in confirmed_tidx:
                prev_ms = times[confirmed_tidx[no - 1]]
            else:
                prev_ms = None
            entry = {"no": no, "confirmed": None, "lap_time": None, "groups": []}
            if no in confirmed_tidx:
                r = confirmed_reading[no]
                entry["confirmed"] = r
                if prev_ms is not None:
                    entry["lap_time"] = r["cross_ms"] - prev_ms
                laps.append(entry)
                continue
            for tidx in candidate_tidx.get(no, []):
                idxs = groups[tidx]
                ts = times[tidx]
                is_open = open_lap == no and open_ts == ts
                g = {
                    "tidx": tidx, "cross_ms": ts, "n_readings": len(idxs),
                    "lap_time": (ts - prev_ms) if prev_ms is not None else None,
                    "open": is_open, "open_url": review_url(lap=no, t=ts, page=1),
                    "close_url": review_url(lap=None, t=None, page=None),
                    "readings": None, "pager": None,
                }
                if is_open:
                    pager = reading_pager(len(idxs), page_arg("page"))
                    g["pager"] = pager
                    g["readings"] = [
                        rows[idxs[k]] for k in pager["items"]
                    ]
                entry["groups"].append(g)
            laps.append(entry)

        # 原始读数按时刻翻看：?raw=时刻组页码（每组一页），未指定时折叠
        raw_open = "raw" in request.args
        raw_groups = []
        for tidx, idxs in enumerate(groups):
            raw_groups.append({
                "tidx": tidx, "cross_ms": times[tidx],
                "n_readings": len(idxs),
                "readings": [rows[i] for i in idxs],
            })
        raw_pages = len(raw_groups)
        raw_page = min(page_arg("raw"), max(1, raw_pages))
        raw_current = raw_groups[raw_page - 1] if (raw_groups and raw_open) else None
        raw_pager = {
            "page": raw_page, "pages": raw_pages,
            "prev_url": review_url(raw=raw_page - 1) if raw_page > 1 else None,
            "next_url": review_url(raw=raw_page + 1) if raw_page < raw_pages else None,
        }
        return render_template(
            "review.html", race=race, bib=bib, part=part, laps=laps,
            split_count=state["count"], upload_names=upload_names,
            raw_groups=raw_groups, raw_current=raw_current, raw_pager=raw_pager,
            raw_open=raw_open, page_size=READING_PAGE_SIZE,
        )

    @app.post("/races/<int:rid>/bibs/<bib>/confirm")
    def confirm(rid, bib):
        db = get_db()
        try:
            lap_no = int(request.form.get("lap_no", ""))
            reading_id = int(request.form.get("reading_id", ""))
        except ValueError:
            abort(400)
        # 保存时重新校验：页面打开后可能有补报或其他圈被确认
        db.execute("BEGIN IMMEDIATE")
        try:
            race = db.execute("SELECT * FROM races WHERE id = ?", (rid,)).fetchone()
            part = db.execute(
                "SELECT * FROM participants WHERE race_id = ? AND bib = ?", (rid, bib)
            ).fetchone()
            if race is None or part is None:
                db.execute("ROLLBACK")
                abort(404)
            if not (1 <= lap_no <= race["lap_count"]):
                db.execute("ROLLBACK")
                abort(400)
            reading = db.execute(
                "SELECT * FROM readings WHERE id = ? AND race_id = ? AND bib = ?",
                (reading_id, rid, bib),
            ).fetchone()
            if reading is None:
                db.execute("ROLLBACK")
                flash("冲突：读数不存在或不属于该参赛号，已保留原决定。", "error")
                return redirect(url_for("review", rid=rid, bib=bib))
            existing = {
                c["lap_no"]: c["reading_id"]
                for c in db.execute(
                    "SELECT lap_no, reading_id FROM confirmations "
                    "WHERE race_id = ? AND bib = ?", (rid, bib))
            }
            if lap_no in existing:
                db.execute("ROLLBACK")
                if existing[lap_no] == reading_id:
                    flash(f"第 {lap_no} 圈此前已确认该读数。", "info")
                else:
                    flash(f"冲突：第 {lap_no} 圈已确认其它读数，已保留原决定。", "error")
                return redirect(url_for("review", rid=rid, bib=bib))
            rows = db.execute(
                "SELECT id, cross_ms FROM readings WHERE race_id = ? AND bib = ? "
                "ORDER BY cross_ms, id", (rid, bib)
            ).fetchall()
            times, groups = group_by_timestamp(rows)
            tidx_by_id = {}
            for ti, idxs in enumerate(groups):
                for i in idxs:
                    tidx_by_id[rows[i]["id"]] = ti
            confirmed_tidx = {lap: tidx_by_id[r] for lap, r in existing.items()
                              if r in tidx_by_id}
            chosen_tidx = tidx_by_id.get(reading_id)
            if chosen_tidx is None:
                db.execute("ROLLBACK")
                flash("冲突：读数不存在或不属于该参赛号，已保留原决定。", "error")
                return redirect(url_for("review", rid=rid, bib=bib))
            # 该圈确认后只采用所选读数：固定其时刻组
            confirmed_tidx[lap_no] = chosen_tidx
            candidates, ok = compute_candidate_times(
                times, part["start_ms"], race["lap_count"],
                race["min_lap_ms"], race["max_lap_ms"], confirmed_tidx,
            )
            if ok and chosen_tidx in candidates.get(lap_no, ()):
                db.execute(
                    "INSERT INTO confirmations (race_id, bib, lap_no, reading_id) "
                    "VALUES (?,?,?,?)",
                    (rid, bib, lap_no, reading_id),
                )
                db.execute("COMMIT")
                flash(f"第 {lap_no} 圈已确认读数 {reading['reading_uid']}。", "success")
            else:
                db.execute("ROLLBACK")
                flash("冲突：所选读数无法与已确认的圈次拼成完整分圈，已保留原决定。", "error")
        except Exception:
            db.execute("ROLLBACK")
            raise
        return redirect(url_for("review", rid=rid, bib=bib))

    @app.post("/races/<int:rid>/bibs/<bib>/revoke")
    def revoke(rid, bib):
        db = get_db()
        try:
            lap_no = int(request.form.get("lap_no", ""))
        except ValueError:
            abort(400)
        db.execute(
            "DELETE FROM confirmations WHERE race_id = ? AND bib = ? AND lap_no = ?",
            (rid, bib, lap_no),
        )
        flash(f"已撤销第 {lap_no} 圈的确认。", "info")
        return redirect(url_for("review", rid=rid, bib=bib))

    # ---------------- 分圈下载 ----------------

    @app.get("/races/<int:rid>/downloads")
    def downloads(rid):
        db = get_db()
        race = get_race_or_404(db, rid)
        parts = db.execute(
            "SELECT * FROM participants WHERE race_id = ? ORDER BY bib", (rid,)
        ).fetchall()
        items = []
        for p in parts:
            st = build_state(db, race, p)
            status = "unique" if st["count"] == 1 else (
                "ambiguous" if st["count"] >= 2 else "none")
            items.append({"part": p, "status": status})
        return render_template("downloads.html", race=race, items=items)

    @app.get("/races/<int:rid>/bibs/<bib>/splits.csv")
    def splits_csv(rid, bib):
        db = get_db()
        race = get_race_or_404(db, rid)
        part = get_participant_or_404(db, rid, bib)
        state = build_state(db, race, part)
        if state["count"] != 1:
            return Response(
                "该参赛号的分圈不唯一或不存在，已暂停下载。\n",
                status=409, mimetype="text/plain; charset=utf-8",
            )
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\r\n")
        w.writerow(["lap_no", "reading_uid", "lap_ms"])
        prev = part["start_ms"]
        for lap_no, idx in enumerate(state["split"], 1):
            r = state["rows"][idx]
            w.writerow([lap_no, r["reading_uid"], r["cross_ms"] - prev])
            prev = r["cross_ms"]
        return Response(
            out.getvalue(), mimetype="text/csv",
            headers={"Content-Disposition":
                     f"attachment; filename=splits_race{rid}_{bib}.csv"},
        )

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, threaded=True)
