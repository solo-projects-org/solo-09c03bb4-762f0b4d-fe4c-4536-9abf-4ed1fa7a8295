"""核心业务逻辑：CSV 解析、换表、号段化隔离分类、合格摘录查询。"""
import bisect
import csv
import io
from datetime import datetime

# 清单字段（标准名 -> 可接受的中文/英文表头）
LIST_FIELDS = {
    "ref": ("编号", "ref", "id", "题号", "摘录编号"),
    "issue": ("报期", "issue", "newspaper_issue"),
    "edition": ("影印版", "edition", "facsimile"),
    "page_start": ("起始页", "起止页起", "start_page", "page_start", "from"),
    "page_end": ("终止页", "起止页止", "end_page", "page_end", "to"),
}

# 对照表字段
MAPPING_FIELDS = {
    "issue": ("报期", "issue", "newspaper_issue"),
    "edition": ("影印版", "edition", "facsimile"),
    "facs_page": ("影印页", "facsimile_page", "facs_page", "facs"),
    "base_page": ("底本页", "馆藏底本页", "base_page", "base"),
}


class UploadError(Exception):
    """上传内容不合法（表头缺失、行错误、空文件等）。"""


def decode_bytes(raw):
    """优先 UTF-8（含 BOM），失败再尝试 GBK。"""
    if raw is None:
        return ""
    for enc in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _build_header_map(fieldnames, spec):
    """把实际表头映射到标准字段名，返回 {标准名: 实际列名}。"""
    if not fieldnames:
        raise UploadError("CSV 缺少表头行")
    normalized = {(c or "").strip(): c for c in fieldnames}
    header_map = {}
    missing = []
    for std, aliases in spec.items():
        found = None
        for alias in aliases:
            if alias in normalized:
                found = normalized[alias]
                break
        if found is None:
            missing.append(spec[std][0])
        else:
            header_map[std] = found
    if missing:
        raise UploadError("CSV 缺少必需列：%s" % "、".join(missing))
    return header_map


def _parse_page(value, line_no, label):
    text = (value or "").strip()
    if not text:
        raise UploadError("第 %d 行%s为空" % (line_no, label))
    try:
        num = int(text)
    except ValueError:
        raise UploadError("第 %d 行%s不是整数：%r" % (line_no, label, text))
    if num <= 0:
        raise UploadError("第 %d 行%s必须为正整数：%r" % (line_no, label, text))
    return num


def parse_list_csv(raw):
    """解析训练摘录 / 评测引文清单。

    返回 list[dict(ref, issue, edition, page_start, page_end)]。
    """
    text = decode_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    header_map = _build_header_map(reader.fieldnames, LIST_FIELDS)
    rows = []
    seen = set()
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v):
            continue  # 跳过空行
        ref = (row.get(header_map["ref"]) or "").strip()
        issue = (row.get(header_map["issue"]) or "").strip()
        edition = (row.get(header_map["edition"]) or "").strip()
        if not ref:
            raise UploadError("第 %d 行编号为空" % line_no)
        if not issue:
            raise UploadError("第 %d 行报期为空（编号 %s）" % (line_no, ref))
        if not edition:
            raise UploadError("第 %d 行影印版为空（编号 %s）" % (line_no, ref))
        page_start = _parse_page(row.get(header_map["page_start"]), line_no, "起始页")
        page_end = _parse_page(row.get(header_map["page_end"]), line_no, "终止页")
        if page_start > page_end:
            raise UploadError(
                "第 %d 行起始页 %d 大于终止页 %d（编号 %s）"
                % (line_no, page_start, page_end, ref)
            )
        key = (ref, issue, edition)
        if key in seen:
            raise UploadError("第 %d 行编号重复：%s（同报期同影印版）" % (line_no, ref))
        seen.add(key)
        rows.append(
            dict(
                ref=ref,
                issue=issue,
                edition=edition,
                page_start=page_start,
                page_end=page_end,
            )
        )
    if not rows:
        raise UploadError("CSV 没有任何数据行")
    return rows


def parse_mapping_csv(raw):
    """解析页码对照表。

    返回 list[dict(issue, edition, facs_page, base_page)]。
    """
    text = decode_bytes(raw)
    reader = csv.DictReader(io.StringIO(text))
    header_map = _build_header_map(reader.fieldnames, MAPPING_FIELDS)
    rows = []
    for line_no, row in enumerate(reader, start=2):
        if not any((v or "").strip() for v in row.values() if v):
            continue
        issue = (row.get(header_map["issue"]) or "").strip()
        edition = (row.get(header_map["edition"]) or "").strip()
        if not issue:
            raise UploadError("第 %d 行报期为空" % line_no)
        if not edition:
            raise UploadError("第 %d 行影印版为空" % line_no)
        facs_page = _parse_page(row.get(header_map["facs_page"]), line_no, "影印页")
        base_page = _parse_page(row.get(header_map["base_page"]), line_no, "底本页")
        # 注意：文件内允许同一影印页重复出现，是否冲突（同页对应不同底本页）
        # 由 swap_mapping 在事务内统一判定，冲突时整表退回。
        rows.append(
            dict(
                issue=issue,
                edition=edition,
                facs_page=facs_page,
                base_page=base_page,
            )
        )
    if not rows:
        raise UploadError("对照表没有任何数据行")
    return rows


def replace_entries(conn, kind, rows):
    """整表替换训练摘录或评测引文（在调用方事务内执行）。"""
    if kind not in ("training", "eval"):
        raise ValueError("kind must be training or eval")
    conn.execute("DELETE FROM entries WHERE kind = ?", (kind,))
    conn.executemany(
        """
        INSERT INTO entries (ref, kind, issue, edition, page_start, page_end)
        VALUES (:ref, :kind, :issue, :edition, :page_start, :page_end)
        """,
        [dict(kind=kind, **r) for r in rows],
    )


def swap_mapping(conn, rows, note=""):
    """整表更换页码对照。

    - 同一 (报期, 影印版, 影印页) 对应多个不同底本页 -> 整表退回，
      记录为 rejected 版本，当前生效版本保持不变。
    - 成功 -> 新写入一个 active 版本并返回 (version_id, None)。
    - 冲突 -> 返回 (None, reject_reason)。
    """
    # 冲突检测：同影印页 -> 不同底本页
    facs_to_bases = {}
    for r in rows:
        key = (r["issue"], r["edition"], r["facs_page"])
        facs_to_bases.setdefault(key, set()).add(r["base_page"])
    conflicts = {k: sorted(v) for k, v in facs_to_bases.items() if len(v) > 1}
    # with conn: 在已有事务中为保存点，在自动提交模式下开启新事务，两种调用都兼容。
    with conn:
        if conflicts:
            reason_parts = [
                "%s / %s 影印第 %d 页同时对应底本第 %s 页"
                % (issue, edition, facs, "、".join(str(p) for p in bases))
                for (issue, edition, facs), bases in sorted(conflicts.items())
            ]
            reason = "；".join(reason_parts)
            cur = conn.execute(
                """
                INSERT INTO mapping_versions (created_at, status, note, reject_reason)
                VALUES (?, 'rejected', ?, ?)
                """,
                (datetime.now().isoformat(timespec="seconds"), note, reason),
            )
            rejected_id = cur.lastrowid
            conn.executemany(
                """
                INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page)
                VALUES (:version_id, :issue, :edition, :facs_page, :base_page)
                """,
                [dict(version_id=rejected_id, **r) for r in rows],
            )
            return None, reason

        cur = conn.execute(
            """
            INSERT INTO mapping_versions (created_at, status, note, reject_reason)
            VALUES (?, 'active', ?, '')
            """,
            (datetime.now().isoformat(timespec="seconds"), note),
        )
        version_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO mapping_entries (version_id, issue, edition, facs_page, base_page)
            VALUES (:version_id, :issue, :edition, :facs_page, :base_page)
            """,
            [dict(version_id=version_id, **r) for r in rows],
        )
    return version_id, None


def get_active_version_id(conn):
    row = conn.execute(
        "SELECT id FROM mapping_versions WHERE status = 'active' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


# ---------------------------------------------------------------------------
# 号段化筛查
#
# 旧实现对每条清单逐页 range 枚举：一个长达数万页的缺页缺口会产生同数量的
# 缺失整数列表与页面文本，工作量/内存随缺口页数线性增长。这里改为：
#   1. SQL 只读取两份清单页段所引用的对照行（临时表 JOIN 过滤）；
#   2. 缺页用“连续闭区间”表示，区间补集只扫描已有的对照点；
#   3. 相同影印页重复上报的相同对照去重，按一页计算。
# 因此筛查与下载准备的开销只随“被引用页段内的对照点数/号段数”增长，
# 不随同一个缺口内部的页数增长。
# ---------------------------------------------------------------------------

EN_DASH = "–"


def format_range(start, end):
    """闭区间展示文本：单页显示 ``7``，连续段显示 ``100–109``。"""
    if start == end:
        return str(start)
    return "%d%s%d" % (start, EN_DASH, end)


def format_ranges(ranges):
    """[(a, b), ...] -> ['a', 'a–b', ...]。"""
    return [format_range(a, b) for a, b in ranges]


def complement_ranges(start, end, sorted_points):
    """求 ``[start, end]`` 内没有对照点的连续闭区间。

    ``sorted_points`` 是已去重、已排序且落在该段内的影印页。
    扫描成本 O(k)（k 为段内对照点数），与缺口长度无关：
    例如 ``complement_ranges(1, 2_000_000, [1, 2_000_000])``
    只返回 ``[(2, 1999999)]``，不会枚举近两百万个缺页。
    """
    missing = []
    cursor = start
    for page in sorted_points:
        if page < start:
            continue
        if page > end:
            break
        if page > cursor:
            missing.append((cursor, page - 1))
        cursor = page + 1
    if cursor <= end:
        missing.append((cursor, end))
    return missing


def compress_numbers(numbers):
    """把整数序列压缩为连续闭区间 ``[(a, b), ...]``（自动排序去重）。"""
    ordered = sorted(set(numbers))
    ranges = []
    for num in ordered:
        if ranges and num == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], num)
        else:
            ranges.append((num, num))
    return ranges


def format_number_ranges(numbers):
    """整数序列 -> 连续号段文本列表（用于看板底本页列的压缩展示）。"""
    return format_ranges(compress_numbers(numbers))


def load_referenced_mappings(conn, version_id, entries):
    """只读取两份清单所有页段引用到的对照表行。

    把清单的每个起止页段登记进连接私有的临时表 ``_ref_segments``，
    再与 ``mapping_entries`` 按 ``(报期, 影印版)`` 相等且
    ``影印页 BETWEEN 起 AND 止`` 做 JOIN。不在任何清单页段内的对照行
    （例如整表中与本次清单无关的旧报期/旧版次数据）不会被读入 Python。
    """
    segments = []
    seen = set()
    for e in entries:
        seg = (e["issue"], e["edition"], e["page_start"], e["page_end"])
        if seg not in seen:
            seen.add(seg)
            segments.append(seg)
    if not segments or not version_id:
        return []

    conn.execute("DROP TABLE IF EXISTS temp._ref_segments")
    conn.execute(
        "CREATE TEMP TABLE _ref_segments ("
        "issue TEXT NOT NULL, edition TEXT NOT NULL, "
        "page_start INTEGER NOT NULL, page_end INTEGER NOT NULL)"
    )
    conn.executemany(
        "INSERT INTO _ref_segments "
        "(issue, edition, page_start, page_end) VALUES (?, ?, ?, ?)",
        segments,
    )
    try:
        rows = conn.execute(
            """
            SELECT m.issue AS issue,
                   m.edition AS edition,
                   m.facs_page AS facs_page,
                   m.base_page AS base_page
            FROM mapping_entries m
            JOIN _ref_segments s
              ON m.issue = s.issue
             AND m.edition = s.edition
             AND m.facs_page BETWEEN s.page_start AND s.page_end
            WHERE m.version_id = ?
            """,
            (version_id,),
        ).fetchall()
    finally:
        conn.execute("DROP TABLE IF EXISTS temp._ref_segments")
    return rows


def classify(conn, version_id):
    """按指定对照版本计算所有训练摘录的处置结果（号段化筛查）。

    返回 dict:
      issues:   {issue: {'status': 'active'|'paused', 'reason': str}}
      training: list[dict(条目字段 + status + eval_refs +
                          missing_ranges + missing_pages(号段文本) +
                          base_pages + base_ranges)]
      eval:     list[dict(条目字段 + missing_ranges + missing_pages)]

    状态：quarantined（隔离）/ pending（待核）/ qualified（合格）/
          paused（该期暂停供数）。
    """
    entries = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM entries ORDER BY kind DESC, issue, ref"
        ).fetchall()
    ]
    eval_rows = [e for e in entries if e["kind"] == "eval"]
    training_rows = [e for e in entries if e["kind"] == "training"]

    # 1) 仅读取两份清单页段引用的对照；完全相同的重复对照去重，按一页算。
    scoped = load_referenced_mappings(conn, version_id, entries)
    distinct_pairs = {
        (r["issue"], r["edition"], r["facs_page"], r["base_page"])
        for r in scoped
    }
    facs_bases = {}
    mapped_pages = {}
    for issue, edition, facs_page, base_page in sorted(distinct_pairs):
        facs_bases.setdefault((issue, edition, facs_page), set()).add(base_page)
        mapped_pages.setdefault((issue, edition), set()).add(facs_page)
    # 生效版本已由 swap_mapping 保证同页不冲突；若出现意外冲突，
    # 该影印页不进查找表，按缺对照保守处理（推动人工核查）。
    facs_lookup = {
        key: next(iter(bases))
        for key, bases in facs_bases.items()
        if len(bases) == 1
    }
    mapped_sorted = {key: sorted(pages) for key, pages in mapped_pages.items()}

    def analyze(entry):
        """单条清单：返回 (底本页集合, 缺页号段[(a,b)], 缺页号段文本)。"""
        key = (entry["issue"], entry["edition"])
        points = mapped_sorted.get(key, [])
        lo = bisect.bisect_left(points, entry["page_start"])
        hi = bisect.bisect_right(points, entry["page_end"])
        in_segment = points[lo:hi]
        missing_ranges = complement_ranges(
            entry["page_start"], entry["page_end"], in_segment
        )
        bases = set()
        for page in in_segment:
            base = facs_lookup.get((key[0], key[1], page))
            if base is not None:
                bases.add(base)
        return bases, missing_ranges, format_ranges(missing_ranges)

    # 2) 评测引文：每期底本页并集 + 每条引文的缺页号段。
    eval_info = {}
    issue_eval_bases = {}
    issue_eval_missing = {}
    for e in eval_rows:
        bases, missing_ranges, labels = analyze(e)
        eval_info[e["ref"]] = (bases, missing_ranges, labels)
        issue_eval_bases.setdefault(e["issue"], set()).update(bases)
        if missing_ranges:
            issue_eval_missing.setdefault(e["issue"], []).append((e["ref"], labels))

    # 3) 期状态：任一评测引文缺对照 -> 整期暂停供数（规则不变）。
    issues = {}
    for issue in sorted({e["issue"] for e in entries}):
        bad = issue_eval_missing.get(issue)
        if bad:
            reason = "；".join(
                "评测引文 %s 缺对照影印页号段：%s" % (ref, "、".join(labels))
                for ref, labels in bad
            )
            issues[issue] = dict(status="paused", reason=reason)
        else:
            issues[issue] = dict(status="active", reason="")

    eval_out = []
    for e in eval_rows:
        _, missing_ranges, labels = eval_info[e["ref"]]
        eval_out.append(
            dict(
                e,
                missing_ranges=missing_ranges,
                missing_pages=labels,
            )
        )

    # 4) 训练摘录处置：暂停优先，其次待核，再按底本页重合隔离；
    #    隔离时逐条评测引文比对，列全所有共用底本页的题号。
    training_out = []
    for t in training_rows:
        bases, missing_ranges, labels = analyze(t)
        issue_status = issues.get(t["issue"], dict(status="active"))["status"]

        shared_refs = []
        if not missing_ranges:
            for e in eval_rows:
                if e["issue"] != t["issue"]:
                    continue
                if eval_info[e["ref"]][0] & bases:
                    shared_refs.append(e["ref"])
            shared_refs.sort()

        if issue_status == "paused":
            status = "paused"
        elif missing_ranges:
            status = "pending"
        elif shared_refs:
            status = "quarantined"
        else:
            status = "qualified"

        base_pages = sorted(bases)
        training_out.append(
            dict(
                t,
                status=status,
                eval_refs=shared_refs,
                missing_ranges=missing_ranges,
                missing_pages=labels,
                base_pages=base_pages,
                base_ranges=format_number_ranges(base_pages),
            )
        )

    return dict(issues=issues, training=training_out, eval=eval_out)


def qualified_refs(conn, version_id):
    """供下载：仅合格摘录（暂停期不供数，缺对照待核、共用底本页隔离均排除）。

    返回 list[dict]，在调用处立即物化为列表，保证整次下载固定在同一版对照。
    筛查为号段化实现，长缺口不会逐页展开或逐页占用内存。
    """
    result = classify(conn, version_id)
    return [t for t in result["training"] if t["status"] == "qualified"]
