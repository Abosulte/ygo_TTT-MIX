#!/usr/bin/env python3
"""把 TTT-MIX 目录打成 YGOPro 可读的 .ypk（本质是 ZIP，客户端用 EFAT_ZIP 打开）。

条目路径相对包根，不套 TTT-MIX/；顺序和时间戳固定以便复现；新增 cdb 自动纳入。
"""
import argparse
import pathlib
import re
import sqlite3
import sys
import zipfile

ROOT_FILES = [
    "1_goat_base_TTT.cdb",
    "2_408_only_TTT.cdb",
    "3_506_only_TTT.cdb",
    "4_AI_cards_TTT.cdb",
    "5_Neweffect_TTT.cdb",
    "6_SC_Newtext_TTT.cdb",
    "lflist.conf",
]
TOP_DIRS = ["pics", "script"]
FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def root_files(src: pathlib.Path):
    """按固定顺序返回根目录条目；新增 cdb 自动追加，非预期文件直接报错。"""
    actual = sorted(
        p.name for p in src.iterdir()
        if p.is_file() and not p.name.startswith(".")
    )
    missing = [name for name in ROOT_FILES if name not in actual]
    if missing:
        raise SystemExit(f"缺少根目录文件: {missing}")

    extra = [name for name in actual if name not in ROOT_FILES]
    extra_cdb = sorted(name for name in extra if name.endswith(".cdb"))
    unexpected = [name for name in extra if not name.endswith(".cdb")]
    if unexpected:
        raise SystemExit(
            f"根目录出现未识别文件（请确认是否应打包）: {unexpected}"
        )
    if extra_cdb:
        print(f"注意: 自动纳入新增 cdb: {extra_cdb}")
    return ROOT_FILES + extra_cdb


def iter_entries(src: pathlib.Path):
    for name in root_files(src):
        yield name, src / name
    for dirname in TOP_DIRS:
        d = src / dirname
        if not d.is_dir():
            raise SystemExit(f"缺少目录: {d}")
        yield dirname + "/", None
        for p in sorted(d.rglob("*")):
            rel = p.relative_to(src).as_posix()
            if p.is_dir():
                yield rel + "/", None
            elif p.is_file() and not p.name.startswith("."):
                yield rel, p


def pack(src: pathlib.Path, out: pathlib.Path):
    out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    # 自定义 ZipInfo 时 ZipFile 的 compresslevel 不会生效；不写该参数以免误导。
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, p in iter_entries(src):
            is_dir = name.endswith("/")
            zi = zipfile.ZipInfo(name, date_time=FIXED_TIME)
            zi.create_system = 0
            zi.compress_type = zipfile.ZIP_STORED if is_dir else zipfile.ZIP_DEFLATED
            zi.external_attr = (0o40775 if is_dir else 0o100644) << 16
            z.writestr(zi, b"" if is_dir else p.read_bytes())
            count += 1
    print(f"打包完成: {out} ({count} 个条目, {out.stat().st_size} 字节)")


def require_sqlite():
    if not all(hasattr(sqlite3.Connection, name) for name in ("serialize", "deserialize")):
        raise SystemExit("打包和校验需要 Python 3.11 或更高版本，并且 SQLite 支持 serialize / deserialize。"
                         "建议使用官方 Python 3.12。")


def check_database(data: bytes):
    require_sqlite()
    if not data.startswith(b"SQLite format 3\x00"):
        raise ValueError("不是 SQLite 数据库")
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize(data)
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("数据库完整性检查失败")
        for table, other in (("datas", "texts"), ("texts", "datas")):
            if db.execute(f"SELECT id FROM {table} EXCEPT SELECT id FROM {other} LIMIT 1").fetchone():
                raise ValueError("datas 与 texts 的卡号不一致")
    finally:
        db.close()


def verify(path: pathlib.Path) -> bool:
    ok = True
    with path.open("rb") as f:
        magic = f.read(4)
    if magic != b"PK\x03\x04":
        print("错误: 文件头不是 PK\\x03\\x04，这不是 ZIP，客户端读不到")
        return False
    with zipfile.ZipFile(path) as z:
        bad = z.testzip()
        if bad:
            print(f"错误: 损坏条目 {bad}")
            ok = False
        names = z.namelist()
        required = list(ROOT_FILES) + [d + "/" for d in TOP_DIRS]
        for req in required:
            if req not in names:
                print(f"错误: 缺少条目 {req}")
                ok = False
        for n in names:
            if n.startswith("/") or ".." in n.split("/") or "\\" in n:
                print(f"错误: 非法路径 {n}")
                ok = False
        for cdb in names:
            if cdb.endswith(".cdb"):
                try:
                    check_database(z.read(cdb))
                except (ValueError, sqlite3.Error) as exc:
                    print(f"错误: {cdb}: {exc}")
                    ok = False
        for n in names:
            if n.startswith("pics/") and n.endswith(".jpg"):
                if z.read(n)[:3] != b"\xff\xd8\xff":
                    print(f"错误: 卡图不是 JPEG: {n}")
                    ok = False
            m = re.fullmatch(r"script/c(\d+)\.lua", n)
            if m:
                script = z.read(n).decode("utf-8", "replace")
                # 兼容老写法 c<id>.initial_effect 与现代 GetID() + s.initial_effect
                legacy_entry = f"function c{m.group(1)}.initial_effect"
                modern_entry = "function s.initial_effect" in script and "GetID()" in script
                if legacy_entry not in script and not modern_entry:
                    print(f"错误: 脚本缺少可识别的 initial_effect 入口: {n}")
                    ok = False
    if ok:
        print(f"校验通过: {path} ({len(names)} 个条目)")
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="TTT-MIX", help="未打包目录")
    ap.add_argument("--out", default="dist/TTT-MIX.ypk", help="输出 ypk")
    ap.add_argument("--verify", help="只校验已有 ypk")
    args = ap.parse_args()
    require_sqlite()
    if args.verify:
        sys.exit(0 if verify(pathlib.Path(args.verify)) else 1)
    src = pathlib.Path(args.source)
    out = pathlib.Path(args.out)
    if not src.is_dir():
        raise SystemExit(f"源目录不存在: {src}")
    pack(src, out)
    if not verify(out):
        sys.exit(1)


if __name__ == "__main__":
    main()
