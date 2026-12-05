"""Flask 路由：清单上传、对照表换表、隔离看板、流式下载。"""
import csv
import io
import os
import time

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db
from .logic import (
    UploadError,
    classify,
    get_active_version_id,
    parse_list_csv,
    parse_mapping_csv,
    qualified_refs,
    replace_entries,
    swap_mapping,
)

bp = Blueprint("main", __name__)

SAMPLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")

STATUS_LABELS = {
    "qualified": "合格",
    "quarantined": "隔离",
    "pending": "待核",
    "paused": "暂停供数",
}

# 样例换表白名单：文件名 -> 按钮说明（同时作为版本留痕说明）
SAMPLE_MAPPINGS = {
    "sample_mapping_v1.csv": "样例对照 v1（T001、T002 隔离，T003 合格）",
    "sample_mapping_v2.csv": "样例对照 v2（T002 解除隔离、T004 由待核转合格）",
    "sample_mapping_v3_conflict.csv": "样例对照 v3（含冲突，应整表退回）",
    "sample_mapping_longgap_v1.csv": "长缺口对照·补录前（2 万页缺口只录两端点，含 1 条重复对照）",
    "sample_mapping_longgap_filled.csv": "长缺口对照·补齐后（全段逐页补录，重判后可下载）",
}

# 长缺口试玩场景：两份清单 + 补录前稀疏对照 + 补齐后对照。
LONGGAP_TRAINING = "sample_long_training.csv"
LONGGAP_EVAL = "sample_long_eval.csv"
LONGGAP_MAPPING = "sample_mapping_longgap_v1.csv"
LONGGAP_FILLED = "sample_mapping_longgap_filled.csv"


def _dashboard_data():
    conn = db.get_db()
    # 整页看板在同一个已提交快照内取“两份清单 + 生效对照 + 版本列表”，
    # 保证一次渲染对应一份完整、已提交的数据对。
    with db.read_snapshot(conn):
        version_id = get_active_version_id(conn)
        version = None
        if version_id:
            version = conn.execute(
                "SELECT * FROM mapping_versions WHERE id = ?", (version_id,)
            ).fetchone()
        data = classify(conn, version_id) if version_id else None
        counts = dict(
            training=conn.execute(
                "SELECT COUNT(*) c FROM entries WHERE kind = 'training'"
            ).fetchone()["c"],
            eval=conn.execute(
                "SELECT COUNT(*) c FROM entries WHERE kind = 'eval'"
            ).fetchone()["c"],
        )
        versions = conn.execute(
            "SELECT * FROM mapping_versions ORDER BY id DESC"
        ).fetchall()
    return dict(
        data=data,
        active_version=version,
        counts=counts,
        versions=versions,
        status_labels=STATUS_LABELS,
        sample_mappings=SAMPLE_MAPPINGS,
        longgap=dict(
            training=LONGGAP_TRAINING,
            eval=LONGGAP_EVAL,
            mapping=LONGGAP_MAPPING,
            filled=LONGGAP_FILLED,
        ),
    )


@bp.route("/")
def index():
    return render_template("index.html", **_dashboard_data())


def _read_upload(field):
    file = request.files.get(field)
    if file is None or not file.filename:
        raise UploadError("请选择要上传的 CSV 文件")
    return file.read(), file.filename


@bp.route("/upload/training", methods=["POST"])
def upload_training():
    conn = db.get_db()
    try:
        raw, name = _read_upload("file")
        rows = parse_list_csv(raw)
        conn.execute("BEGIN")
        replace_entries(conn, "training", rows)
        conn.commit()
    except UploadError as exc:
        conn.rollback()
        flash("训练摘录上传失败：%s" % exc, "error")
    except Exception as exc:  # 防御：任何异常都不污染数据
        conn.rollback()
        flash("训练摘录上传失败：%s" % exc, "error")
    else:
        flash("训练摘录已整表替换，共 %d 条（来源 %s）。" % (len(rows), name), "ok")
    return redirect(url_for("main.index"))


@bp.route("/upload/eval", methods=["POST"])
def upload_eval():
    conn = db.get_db()
    try:
        raw, name = _read_upload("file")
        rows = parse_list_csv(raw)
        conn.execute("BEGIN")
        replace_entries(conn, "eval", rows)
        conn.commit()
    except UploadError as exc:
        conn.rollback()
        flash("评测引文上传失败：%s" % exc, "error")
    except Exception as exc:
        conn.rollback()
        flash("评测引文上传失败：%s" % exc, "error")
    else:
        flash("评测引文已整表替换，共 %d 条（来源 %s）。" % (len(rows), name), "ok")
    return redirect(url_for("main.index"))


@bp.route("/mapping/upload", methods=["POST"])
def upload_mapping():
    note = request.form.get("note", "").strip()
    conn = db.get_db()
    try:
        raw, name = _read_upload("file")
        rows = parse_mapping_csv(raw)
        version_id, reason = swap_mapping(conn, rows, note=note or ("上传 %s" % name))
    except UploadError as exc:
        conn.rollback()
        flash("对照表上传失败：%s（未创建任何版本，继续按旧表供数）" % exc, "error")
    except Exception as exc:
        conn.rollback()
        flash("对照表上传失败：%s（继续按旧表供数）" % exc, "error")
    else:
        if reason:
            flash("对照表已退回：%s。旧生效版本保持不变，继续按旧表供数。" % reason, "error")
        else:
            flash("对照表更换成功，新生效版本 #%d，共 %d 行。" % (version_id, len(rows)), "ok")
    return redirect(url_for("main.index"))


@bp.route("/mapping/sample/<filename>", methods=["POST"])
def use_sample_mapping(filename):
    if filename not in SAMPLE_MAPPINGS:
        flash("未知样例：%s" % filename, "error")
        return redirect(url_for("main.index"))
    path = os.path.join(SAMPLE_DIR, filename)
    try:
        with open(path, "rb") as fh:
            rows = parse_mapping_csv(fh.read())
        conn = db.get_db()
        version_id, reason = swap_mapping(conn, rows, note=SAMPLE_MAPPINGS[filename])
    except UploadError as exc:
        flash("样例对照表解析失败：%s" % exc, "error")
    else:
        if reason:
            flash("样例 %s 被退回：%s。继续按旧表供数。" % (filename, reason), "error")
        else:
            flash("样例换表成功：%s -> 生效版本 #%d。" % (filename, version_id), "ok")
    return redirect(url_for("main.index"))


def _load_sample_bundle(training_name, eval_name, mapping_name, ok_message):
    """载入一组“两份清单 + 一张对照表”的样例包（单事务替换清单，再版本化换表）。"""
    with open(os.path.join(SAMPLE_DIR, training_name), "rb") as fh:
        training = parse_list_csv(fh.read())
    with open(os.path.join(SAMPLE_DIR, eval_name), "rb") as fh:
        evals = parse_list_csv(fh.read())
    with open(os.path.join(SAMPLE_DIR, mapping_name), "rb") as fh:
        mapping = parse_mapping_csv(fh.read())
    conn = db.get_db()
    conn.execute("BEGIN")
    replace_entries(conn, "training", training)
    replace_entries(conn, "eval", evals)
    conn.commit()
    version_id, reason = swap_mapping(conn, mapping, note=SAMPLE_MAPPINGS[mapping_name])
    if reason:
        flash("样例对照表冲突被退回：%s；清单已替换，继续按旧生效表供数。" % reason, "error")
    else:
        flash(
            ok_message % (len(training), len(evals), version_id),
            "ok",
        )
    return redirect(url_for("main.index"))


@bp.route("/samples/load", methods=["POST"])
def load_samples():
    """一次性载入基础样例训练摘录、评测引文和 v1 对照表。"""
    try:
        return _load_sample_bundle(
            "sample_training.csv",
            "sample_eval.csv",
            "sample_mapping_v1.csv",
            "样例已载入：训练摘录 %d 条、评测引文 %d 条、对照版本 #%d。",
        )
    except (OSError, UploadError) as exc:
        flash("样例载入失败：%s" % exc, "error")
        return redirect(url_for("main.index"))
    except Exception as exc:  # 防御：失败不留半截清单
        db.get_db().rollback()
        flash("样例载入失败：%s" % exc, "error")
        return redirect(url_for("main.index"))


@bp.route("/samples/load_longgap", methods=["POST"])
def load_longgap_samples():
    """载入长缺口试玩场景：跨 2 万页的清单段 + 补录前稀疏对照（含重复对照）。"""
    try:
        return _load_sample_bundle(
            LONGGAP_TRAINING,
            LONGGAP_EVAL,
            LONGGAP_MAPPING,
            "长缺口样例已载入：训练摘录 %d 条、评测引文 %d 条、"
            "补录前对照版本 #%d（缺页按连续号段压缩显示）。",
        )
    except (OSError, UploadError) as exc:
        flash("长缺口样例载入失败：%s" % exc, "error")
        return redirect(url_for("main.index"))
    except Exception as exc:
        db.get_db().rollback()
        flash("长缺口样例载入失败：%s" % exc, "error")
        return redirect(url_for("main.index"))


@bp.route("/reset", methods=["POST"])
def reset_all():
    """清空全部数据（自测/演示用，单事务）。"""
    conn = db.get_db()
    with conn:
        conn.execute("DELETE FROM mapping_entries")
        conn.execute("DELETE FROM mapping_versions")
        conn.execute("DELETE FROM entries")
    flash("已清空全部清单与对照表。", "ok")
    return redirect(url_for("main.index"))


@bp.route("/download/qualified.csv")
def download_qualified():
    """流式下载合格摘录。

    下载开始时在一个已提交快照内固定当前生效对照版本（version_id 随文件名
    输出）并立即物化合格列表，下载进行中换表不影响本次结果；换表成功后
    新发起的下载才用新版。slow=1 时每行延时，便于在浏览器里边下载边试换表。
    CSV 表头与单元格格式与旧版完全一致。
    """
    conn = db.get_db()
    with db.read_snapshot(conn):
        version_id = get_active_version_id(conn)
        if version_id is None:
            flash("还没有生效的页码对照表，无法下载。", "error")
            return redirect(url_for("main.index"))
        # 立即物化：本次下载始终使用同一版对照与发起时的清单，不受后续换表影响。
        rows = qualified_refs(conn, version_id)
    slow = request.args.get("slow") == "1"
    delay = current_app.config["DOWNLOAD_SLEEP"]

    def generate():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["编号", "报期", "影印版", "起始页", "终止页", "对应底本页", "对照版本号"]
        )
        yield buf.getvalue()
        for t in rows:
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    t["ref"],
                    t["issue"],
                    t["edition"],
                    t["page_start"],
                    t["page_end"],
                    "-".join(
                        str(p) for p in t["base_pages"]
                    ) if t["base_pages"] else "",
                    version_id,
                ]
            )
            yield buf.getvalue()
            if slow:
                time.sleep(delay)
        if not rows:
            yield "# 本次按对照版本 #%d 计算，没有合格摘录\n" % version_id

    headers = {
        "Content-Disposition": (
            "attachment; filename=qualified_mapping_v%d.csv" % version_id
        ),
        "X-Mapping-Version": str(version_id),
    }
    return Response(
        _with_bom(generate()),
        mimetype="text/csv; charset=utf-8",
        headers=headers,
    )


def _with_bom(generator):
    """Excel 兼容：文件开头写 UTF-8 BOM。"""
    yield "﻿"
    for chunk in generator:
        yield chunk
