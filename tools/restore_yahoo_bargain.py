# -*- coding: utf-8 -*-
"""
把误标 lost 的雅虎闲置议价单改回 watching。

默认读项目 data/yahoo_bargain_records.json。
生产机若代码在 D:\\PythonProject\\paypay，请用 --file 指到那份 JSON。

用法（项目根目录）:
  python tools/restore_yahoo_bargain.py 1120415 1120419 1120421
  python tools/restore_yahoo_bargain.py --file D:\\PythonProject\\paypay\\data\\yahoo_bargain_records.json 1120415 1120419 1120421
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.order.yahoo_bargain_store import YahooBargainStore  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="恢复议价盯价单")
    parser.add_argument("order_ids", nargs="+", help="订单 ID，如 1120415")
    parser.add_argument(
        "--file",
        default="",
        help="yahoo_bargain_records.json 路径，默认项目 data/yahoo_bargain_records.json",
    )
    parser.add_argument(
        "--note",
        default="人工恢复盯价（页面未打开完整被误判标题不一致）",
        help="写入记录的 note",
    )
    args = parser.parse_args()
    path = (args.file or "").strip() or str(ROOT / "data" / "yahoo_bargain_records.json")
    cfg = {"yahoo_fleamarket": {"bargain_records_file": path}}
    store = YahooBargainStore(cfg)
    print("文件:", store.path)
    if not Path(store.path).exists():
        print("文件不存在，请确认生产目录。")
        return 1
    rc = 0
    for oid in args.order_ids:
        rec, msg = store.reopen_watching(str(oid).strip(), note=args.note)
        st = (rec or {}).get("status") if rec else "-"
        print("order=%s -> %s | status=%s" % (oid, msg, st))
        if rec is None or ("恢复为" not in msg and "无需" not in msg):
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
