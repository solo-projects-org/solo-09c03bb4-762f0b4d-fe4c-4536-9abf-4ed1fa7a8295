#!/usr/bin/env python3
"""端到端自测：不依赖网络与 Docker，使用 Flask 测试客户端 + 临时 SQLite。

运行：
    python3 tests/selftest.py
需要 Flask（生产依赖见 requirements.txt）。
"""
import csv
import io
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# 本机系统 Python 无 pip/Flask 时，允许通过 EXTRA_PYLIBS 指向独立依赖目录
# （Docker/venv 内正常安装 Flask 后无需设置）。
_extra = os.environ.get("EXTRA_PYLIBS")
if _extra:
    sys.path.insert(0, _extra)

from app import create_app  # noqa: E402

SAMPLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s" % name)
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (name, detail))


def upload(client, path, content, field="file", note=None):
    data = {field: (io.BytesIO(content.encode("utf-8")), "up.csv")}
    if note is not None:
        data["note"] = note
    return client.post(path, data=data, content_type="multipart/form-data",
                       follow_redirects=True)


def sample(name):
    with open(os.path.join(SAMPLE_DIR, name), "rb") as fh:
        return fh.read().decode("utf-8")


def body(resp):
    return resp.get_data(as_text=True)


def main():
    tmp = tempfile.mkdtemp(prefix="newspaper-test-")
    db_path = os.path.join(tmp, "test.db")
    app = create_app({"DB_PATH": db_path, "DOWNLOAD_SLEEP": 0.2, "TESTING": True})
    client = app.test_client()

    print("== 1. 初始空状态 ==")
    html = body(client.get("/"))
    check("首页可打开", "报纸摘录隔离评测" in html)
    check("无对照版本时提示", "尚无生效对照表" in html)

    print("== 2. 上传校验 ==")
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页\nT1,I1,A,1\n")
    check("缺列被拒绝", "缺少必需列" in body(r))
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页,终止页\nT1,I1,A,5,3\n")
    check("起止页倒挂被拒绝", "起始页 5 大于终止页 3" in body(r))
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页,终止页\nT1,I1,A,x,3\n")
    check("非整数页被拒绝", "不是整数" in body(r))
    r = upload(client, "/upload/training", "编号,报期,影印版,起始页,终止页\n")
    check("空数据被拒绝", "没有任何数据行" in body(r))
    r = upload(client, "/mapping/upload",
               "报期,影印版,影印页\nI1,A,1\n", note="缺列测试")
    check("对照表缺列被拒绝且不建版本", "缺少必需列" in body(r))
    with app.app_context():
        from app.db import get_db
        check("失败上传不留版本", get_db().execute(
            "SELECT COUNT(*) c FROM mapping_versions").fetchone()["c"] == 0)

    print("== 3. 载入样例并核对分类（对照 v1）==")
    r = client.post("/samples/load", follow_redirects=True)
    check("样例载入成功", "样例已载入" in body(r))
    html = body(client.get("/"))
    # v1: T001 与 E001 共用底本 102；T002(102) 与 E001 共用；T003(105,106) 与 E003(105) 共用
    check("T001 隔离并列出 E001", ("T001" in html and "E001" in html))
    check("T002 隔离（v1 影印3->底本102）", "T002" in html)
    check("T003 隔离（共用底本105）", "T003" in html)
    check("T004 待核（影印7 无对照，单页号段显示为 7）", "缺对照影印页号段：7" in html)
    check("1936-02 暂停供数（E005 影印13 缺对照）", "1936-02" in html and "暂停供数" in html)
    check("T005 因该期暂停而不供数", "T005" in html)

    with app.app_context():
        from app.db import get_db
        from app.logic import classify, get_active_version_id
        conn = get_db()
        vid = get_active_version_id(conn)
        result = classify(conn, vid)
        status = {t["ref"]: t["status"] for t in result["training"]}
        check("v1 状态 T001=quarantined", status["T001"] == "quarantined", str(status))
        check("v1 状态 T002=quarantined", status["T002"] == "quarantined", str(status))
        check("v1 状态 T003=quarantined", status["T003"] == "quarantined", str(status))
        check("v1 状态 T004=pending", status["T004"] == "pending", str(status))
        check("v1 状态 T005=paused（暂停优先于隔离判定）",
              status["T005"] == "paused", str(status))
        check("v1 状态 T006=qualified", status["T006"] == "qualified", str(status))
        t1 = next(t for t in result["training"] if t["ref"] == "T001")
        check("T001 涉及题号为 E001", t1["eval_refs"] == ["E001"], str(t1["eval_refs"]))
        check("1936-02 期状态 paused", result["issues"]["1936-02"]["status"] == "paused")
        check("1936-01 期状态 active", result["issues"]["1936-01"]["status"] == "active")

    print("== 4. v1 合格下载（流式、固定版本）==")
    r = client.get("/download/qualified.csv")
    text = body(r)
    check("下载响应头带版本号", r.headers.get("X-Mapping-Version") == "1")
    # v1 下 T001/T002/T003 隔离、T004 待核、T005 暂停，仅 T006 合格
    check("v1 合格下载仅含 T006", "T006" in text and "T001" not in text
          and "T002" not in text and "T005" not in text, text[:200])

    print("== 5. 换表 v2：T002 解除隔离、T004 转合格 ==")
    r = upload(client, "/mapping/upload", sample("sample_mapping_v2.csv"), note="v2 换表")
    check("v2 换表成功", "对照表更换成功，新生效版本 #2" in body(r))
    with app.app_context():
        from app.db import get_db
        from app.logic import classify, get_active_version_id
        conn = get_db()
        check("生效版本切到 2", get_active_version_id(conn) == 2)
        result = classify(conn, 2)
        status = {t["ref"]: t["status"] for t in result["training"]}
        check("v2 T001 仍隔离", status["T001"] == "quarantined", str(status))
        check("v2 T002 转合格", status["T002"] == "qualified", str(status))
        check("v2 T003 仍隔离（105 共用）", status["T003"] == "quarantined", str(status))
        check("v2 T004 转合格", status["T004"] == "qualified", str(status))
        check("v2 T005 仍随期暂停（暂停优先于隔离判定）",
              status["T005"] == "paused", str(status))
        check("v2 T006 保持合格", status["T006"] == "qualified", str(status))
        check("v2 1936-02 仍暂停", result["issues"]["1936-02"]["status"] == "paused")

    r = client.get("/download/qualified.csv")
    text = body(r)
    check("v2 下载头版本号=2", r.headers.get("X-Mapping-Version") == "2")
    check("v2 下载含 T002", "T002" in text)
    check("v2 下载含 T004", "T004" in text)
    check("v2 下载含 T006", "T006" in text)
    check("v2 下载不含隔离项 T001", "T001" not in text)
    check("v2 下载不含隔离项 T003", "T003" not in text)
    check("v2 下载不含暂停期 T005", "T005" not in text)

    print("== 6. 冲突对照表 v3：整表退回，继续按 v2 供数 ==")
    r = upload(client, "/mapping/upload", sample("sample_mapping_v3_conflict.csv"))
    html = body(r)
    check("冲突被退回并说明冲突页", "对照表已退回" in html and "第 3 页" in html)
    with app.app_context():
        from app.db import get_db
        from app.logic import get_active_version_id
        conn = get_db()
        check("退回后生效版本仍是 2", get_active_version_id(conn) == 2)
        row = conn.execute(
            "SELECT status, reject_reason FROM mapping_versions WHERE id = 3").fetchone()
        check("版本 #3 留痕为 rejected", row["status"] == "rejected" and "103" in row["reject_reason"])
    r = client.get("/download/qualified.csv")
    check("退回后下载仍按 v2", r.headers.get("X-Mapping-Version") == "2" and "T002" in body(r))

    print("== 7. 慢下载期间换表：本次下载固定旧版 ==")
    # 当前生效 v2；发起一个慢下载（v2 合格行 T002、T004，每行 0.2s）
    gen_resp = {}

    def slow_download():
        gen_resp["resp"] = client.get("/download/qualified.csv?slow=1")
        gen_resp["text"] = body(gen_resp["resp"])

    t = threading.Thread(target=slow_download)
    t.start()
    time.sleep(0.3)  # 等下载开始并产出 BOM/表头
    # 下载进行中换回 v1
    r = upload(client, "/mapping/upload", sample("sample_mapping_v1.csv"), note="下载中换表")
    check("下载进行中换表成功", "新生效版本 #4" in body(r))
    t.join(timeout=10)
    check("慢下载完成", "text" in gen_resp)
    check("慢下载响应头固定为发起时版本 v2(#2)",
          gen_resp["resp"].headers.get("X-Mapping-Version") == "2",
          gen_resp["resp"].headers.get("X-Mapping-Version"))
    check("慢下载内容仍是 v2 结果（含 T002/T004）",
          "T002" in gen_resp["text"] and "T004" in gen_resp["text"])
    r = client.get("/download/qualified.csv")
    check("换表后新下载使用新版 #4", r.headers.get("X-Mapping-Version") == "4")
    check("新下载按 v1 仅含 T006", "T006" in body(r) and "T002" not in body(r))

    print("== 8. 清单整表替换与英文表头兼容 ==")
    en_training = "ref,issue,edition,start_page,end_page\nTX1,1936-01,甲编,7,7\n"
    r = upload(client, "/upload/training", en_training)
    check("英文表头清单可上传并整表替换", "已整表替换，共 1 条" in body(r))
    html = body(client.get("/"))
    # 训练表只剩 TX1（T006 是训练表独有编号，版本说明里不会出现）
    check("旧训练摘录已被替换", "TX1" in html and "T006" not in html)
    # 恢复样例数据，保证页面演示可用
    client.post("/samples/load", follow_redirects=True)

    print("== 9. 长缺口样例：号段压缩 / 重复去重 / 只读引用页段 / 复杂度 ==")
    r = client.post("/samples/load_longgap", follow_redirects=True)
    html = body(r)
    check("长缺口样例载入成功", "长缺口样例已载入" in html, html[:300])
    html = body(client.get("/"))
    check("看板压缩显示 LT01 大缺口 2–19999", "2–19999" in html)
    check("看板压缩显示 LE01 缺口 2–10000", "2–10000" in html)
    check("看板压缩显示 LE02 缺口 10001–19999", "10001–19999" in html)
    check("看板显示 LT03 多号段 13–14", "13–14" in html)
    check("看板含长缺口试玩区与载入路由", "长缺口试玩" in html and "/samples/load_longgap" in html)

    with app.app_context():
        from app.db import get_db
        from app.logic import (
            classify,
            complement_ranges,
            get_active_version_id,
            parse_mapping_csv,
        )
        conn = get_db()
        vid_lg = get_active_version_id(conn)
        with open(os.path.join(SAMPLE_DIR, "sample_mapping_longgap_filled.csv"), "rb") as fh:
            filled_count = len(parse_mapping_csv(fh.read()))
        check("补齐样例 CSV 可解析且为 20024 行", filled_count == 20024, str(filled_count))

        res = classify(conn, vid_lg)
        tr = {t["ref"]: t for t in res["training"]}
        ev = {e["ref"]: e for e in res["eval"]}
        check("LT01 缺页区间为单一 (2,19999)",
              [list(x) for x in tr["LT01"]["missing_ranges"]] == [[2, 19999]],
              str(tr["LT01"]["missing_ranges"]))
        check("LT01 缺页文本压缩为 2–19999",
              tr["LT01"]["missing_pages"] == ["2–19999"], str(tr["LT01"]["missing_pages"]))
        check("重复相同对照按一页去重：LT01 底本页仅 [50001,70000]",
              tr["LT01"]["base_pages"] == [50001, 70000], str(tr["LT01"]["base_pages"]))
        check("LT03 缺页区间 [(11,11),(13,14)]",
              [list(x) for x in tr["LT03"]["missing_ranges"]] == [[11, 11], [13, 14]],
              str(tr["LT03"]["missing_ranges"]))
        check("LT03 缺页文本 ['11','13–14']",
              tr["LT03"]["missing_pages"] == ["11", "13–14"],
              str(tr["LT03"]["missing_pages"]))
        check("LT04 补录前即合格", tr["LT04"]["status"] == "qualified", tr["LT04"]["status"])
        check("LT03 补录前待核", tr["LT03"]["status"] == "pending", tr["LT03"]["status"])
        check("LT01/LT02 随 1948-03 暂停",
              tr["LT01"]["status"] == "paused" and tr["LT02"]["status"] == "paused",
              str({k: tr[k]["status"] for k in ("LT01", "LT02")}))
        check("LE01/LE02 缺号段文本",
              ev["LE01"]["missing_pages"] == ["2–10000"]
              and ev["LE02"]["missing_pages"] == ["10001–19999"],
              str({k: ev[k]["missing_pages"] for k in ("LE01", "LE02")}))
        check("1948-03 暂停且原因列全 LE01/LE02 与号段",
              res["issues"]["1948-03"]["status"] == "paused"
              and "LE01" in res["issues"]["1948-03"]["reason"]
              and "LE02" in res["issues"]["1948-03"]["reason"]
              and "10001–19999" in res["issues"]["1948-03"]["reason"],
              res["issues"]["1948-03"]["reason"])
        check("1948-04 正常", res["issues"]["1948-04"]["status"] == "active")

        # 只读两份清单引用页段：插入段外页与无关报期的对照行，结果必须不变。
        conn.execute(
            "INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page) "
            "VALUES (?, '1948-03', '长编', 999999, 1), "
            "(?, '1999-01', '无关版', 1, 1)",
            (vid_lg, vid_lg),
        )
        conn.commit()
        res2 = classify(conn, vid_lg)
        tr2 = {t["ref"]: t for t in res2["training"]}
        check("段外/无关期对照行不进入筛查",
              [list(x) for x in tr2["LT01"]["missing_ranges"]] == [[2, 19999]]
              and tr2["LT01"]["base_pages"] == [50001, 70000],
              str(tr2["LT01"]))

        # 复杂度护栏：200 万页缺口 + 仅两端点对照，不得逐页枚举。
        check("补集函数对 200 万页缺口只产一个区间",
              complement_ranges(1, 2_000_000, [1, 2_000_000]) == [(2, 1_999_999)])
        conn.execute(
            "INSERT INTO entries (ref, kind, issue, edition, page_start, page_end) "
            "VALUES ('MG1', 'training', '1999-09', '巨编', 1, 2000000)"
        )
        conn.execute(
            "INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page) "
            "VALUES (?, '1999-09', '巨编', 1, 1), "
            "(?, '1999-09', '巨编', 2000000, 2)",
            (vid_lg, vid_lg),
        )
        conn.commit()
        t0 = time.perf_counter()
        res3 = classify(conn, vid_lg)
        elapsed = time.perf_counter() - t0
        mg = next(t for t in res3["training"] if t["ref"] == "MG1")
        check("200 万页缺口 classify 仍只返回一个号段",
              [list(x) for x in mg["missing_ranges"]] == [[2, 1999999]]
              and mg["missing_pages"] == ["2–1999999"]
              and len(mg["missing_pages"]) == 1,
              str(mg["missing_ranges"]))
        check("200 万页缺口 classify 耗时 < 2s（实际 %.3fs）" % elapsed, elapsed < 2.0)

    print("== 10. 补齐长缺口对照：按新表重判、隔离列全题号、CSV 格式不变 ==")
    r = client.post(
        "/mapping/sample/sample_mapping_longgap_filled.csv", follow_redirects=True
    )
    html_fill = body(r)
    check("补齐对照样例换表成功",
          "样例换表成功" in html_fill
          and "sample_mapping_longgap_filled.csv" in html_fill,
          html_fill[:300])
    with app.app_context():
        from app.db import get_db
        from app.logic import classify, get_active_version_id
        conn = get_db()
        vid_fill = get_active_version_id(conn)
        check("补齐后生效版本切换到新版本", vid_fill != vid_lg,
              "vid_lg=%s vid_fill=%s" % (vid_lg, vid_fill))
        resf = classify(conn, vid_fill)
        tf = {t["ref"]: t for t in resf["training"]}
        check("补齐后 LT01 隔离", tf["LT01"]["status"] == "quarantined",
              tf["LT01"]["status"])
        check("LT01 列全涉及题号 LE01、LE02",
              tf["LT01"]["eval_refs"] == ["LE01", "LE02"],
              str(tf["LT01"]["eval_refs"]))
        check("LT02 补齐后合格", tf["LT02"]["status"] == "qualified", tf["LT02"]["status"])
        check("LT03 补齐后合格", tf["LT03"]["status"] == "qualified", tf["LT03"]["status"])
        check("LT04 保持合格", tf["LT04"]["status"] == "qualified", tf["LT04"]["status"])
        check("补齐后 1948-03/04 均正常",
              resf["issues"]["1948-03"]["status"] == "active"
              and resf["issues"]["1948-04"]["status"] == "active")
        check("LT01 底本页压缩展示为单段 50001–70000",
              tf["LT01"]["base_ranges"] == ["50001–70000"],
              str(tf["LT01"]["base_ranges"]))

    r = client.get("/download/qualified.csv")
    text = r.get_data(as_text=True)
    check("补齐后下载响应头版本=补齐版",
          r.headers.get("X-Mapping-Version") == str(vid_fill),
          r.headers.get("X-Mapping-Version"))
    if text and text[0] == "\ufeff":
        text = text[1:]
    rows = list(csv.reader(io.StringIO(text)))
    header = rows[0]
    check("CSV 表头沿用原格式（7 列）",
          header == ["编号", "报期", "影印版", "起始页", "终止页", "对应底本页", "对照版本号"],
          str(header))
    data_rows = [row for row in rows[1:] if row and not row[0].startswith("#")]
    rows_by_ref = {row[0]: row for row in data_rows}
    check("补齐后合格 CSV 仅含 LT02/LT03/LT04",
          set(rows_by_ref) == {"LT02", "LT03", "LT04"}, str(set(rows_by_ref)))
    check("CSV 不含隔离项 LT01", "LT01" not in text)
    check("LT02 对应底本页单元格保持逐页 '-' 拼接原格式",
          rows_by_ref["LT02"][5] == "-".join(str(p) for p in range(70001, 70011)),
          rows_by_ref.get("LT02"))
    check("CSV 末列对照版本号一致",
          all(row[6] == str(vid_fill) for row in data_rows),
          str([row[6] for row in data_rows]))

    html = body(client.get("/"))
    check("看板 LT01 行列出全部涉及题号 LE01、LE02",
          "共用底本页的评测题（全部）：<strong>LE01、LE02</strong>" in html)
    check("看板底本页列按号段压缩（不逐页铺开两万页）", "50001–70000" in html)
    check("看板不再出现旧的逐页顿号拼接 50001、50002", "50001、50002" not in html)

    print("== 11. 长缺口场景下冲突换表退回：仍按补齐版出数 ==")
    r = upload(client, "/mapping/upload", sample("sample_mapping_v3_conflict.csv"),
               note="长缺口场景试冲突")
    check("冲突表被退回并提示", "对照表已退回" in body(r))
    with app.app_context():
        from app.db import get_db
        from app.logic import get_active_version_id
        conn = get_db()
        check("退回后生效版本仍是补齐版 #%s" % vid_fill,
              get_active_version_id(conn) == vid_fill)
    r = client.get("/download/qualified.csv")
    text = body(r)
    check("退回后下载头仍为补齐版",
          r.headers.get("X-Mapping-Version") == str(vid_fill),
          r.headers.get("X-Mapping-Version"))
    check("退回后下载内容仍含 LT02/LT03/LT04 且不含 LT01",
          all(x in text for x in ("LT02", "LT03", "LT04")) and "LT01" not in text)

    print("\n结果：%d 通过，%d 失败" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
