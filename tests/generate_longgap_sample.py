#!/usr/bin/env python3
"""生成“长缺口补齐后”对照样例 samples/sample_mapping_longgap_filled.csv。

长缺口试玩场景（与 sample_long_training.csv / sample_long_eval.csv 配套）：
- 1948-03 / 长编：影印页 1–20010 逐页补录到底本页 50001–70010
  （底本页 = 50000 + 影印页）。其中：
    * LT01（1–20000）与 LE01（1–10000）、LE02（10001–20000）
      底本页完全重合 -> 补齐后 LT01 隔离并列出 LE01、LE02；
    * LT02（20001–20010）对应底本 70001–70010，不与任何评测共用 -> 合格。
- 1948-04 / 长编：影印页 1–14 -> 底本 60001–60014，
  LT03（10–14）补齐后合格，LT04（3–4）与 LE03（1–2）不共用 -> 合格。

文件约 2 万行，用于验证：整表写入、号段化筛查与下载准备不会随缺口页数
逐页膨胀。生成器只依赖标准库，可重复运行覆盖输出。
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(os.path.dirname(HERE), "samples")
OUT = os.path.join(SAMPLE_DIR, "sample_mapping_longgap_filled.csv")


def main():
    lines = ["报期,影印版,影印页,底本页"]
    for facs in range(1, 20011):  # 1..20010
        lines.append("1948-03,长编,%d,%d" % (facs, 50000 + facs))
    for facs in range(1, 15):  # 1..14
        lines.append("1948-04,长编,%d,%d" % (facs, 60000 + facs))
    with open(OUT, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(lines) + "\n")
    print("wrote %s with %d data rows" % (OUT, len(lines) - 1))


if __name__ == "__main__":
    main()
