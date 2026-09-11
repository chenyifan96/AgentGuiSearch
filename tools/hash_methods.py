#!/usr/bin/env python3
"""方法级 AST 指纹——机械证明"方法只是被搬走，没被改动一个字符"。

拆分/搬移重构的标准做法：

    # 1. 把上一阶段的指纹存成基线
    git show HEAD:app/tool/browser_use_tool.py > /tmp/base.py
    python tools/hash_methods.py /tmp/base.py > /tmp/before.txt

    # 2. 搬完之后重新计算（新模块一并传进来）
    python tools/hash_methods.py app/tool/browser_use_tool.py \
                                 app/tool/browser/*.py > /tmp/after.txt

    # 3. 逐方法对比。只有"真被改了"的方法才会出现在 diff 里
    diff /tmp/before.txt /tmp/after.txt

    # 只想快速判断"零行为变化"时，用 --hashes-only：搬移必然改变限定名，
    # 所以普通模式下的 diff 一定非空；--hashes-only 去掉限定名后，
    # 干净的搬移会得到**完全空**的 diff，一眼可判。
    python tools/hash_methods.py --hashes-only ... | diff - /tmp/before.hashes

输出每行是 `<指纹>  <限定名>  [装饰器]`，**不含文件名**——这正是关键：方法从
A 文件搬到 B 文件时输出逐字不变，因此 diff 里出现的每一行都一定是真改动，
而不是"位置变了"的噪音。

指纹 = sha256(ast.dump(方法节点))，覆盖装饰器 + 签名 + 方法体。**装饰器必须在
内**：`@staticmethod` 掉了之后，用 `Class.method(page)` 调用仍然正常，只有实例
访问 `obj.method(page)` 才会把 self 绑到 page 上炸掉——这是搬移重构里最阴的一类
回归，本项目的 12306 站点组恰好踩在这个点上。同时用 include_attributes=False
排除行号，避免"整体下移 N 行"造成满屏误报。

退出码：0 = 正常；1 = 同名方法被定义了多次（跨文件重名，会静默丢一个实现）。
"""

import ast
import hashlib
import sys
from pathlib import Path


def _fingerprint(node: ast.AST) -> str:
    """方法节点的 AST 指纹（不含行号，含装饰器）。"""
    dumped = ast.dump(node, annotate_fields=True, include_attributes=False)
    return hashlib.sha256(dumped.encode("utf-8")).hexdigest()[:16]


def _decorators(node: ast.AST) -> str:
    """装饰器的可读形式，仅用于展示，不参与指纹。"""
    names = []
    for dec in node.decorator_list:
        try:
            names.append("@" + ast.unparse(dec))
        except Exception:  # pragma: no cover - 极端畸形 AST
            names.append("@<unparse-error>")
    return " ".join(names)


def collect(path: Path) -> dict:
    """收集一个文件里所有函数/方法 → {限定名: (指纹, 装饰器)}。

    限定名规则：类内方法为 `Class.method`，嵌套类为 `Outer.Inner.method`，
    模块级函数为裸函数名。故意不带文件名——见模块 docstring。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[f"{prefix}{child.name}"] = (
                    _fingerprint(child),
                    _decorators(child),
                )
            elif isinstance(child, ast.ClassDef):
                walk(child, f"{prefix}{child.name}.")

    walk(tree, "")
    return found


def main(argv: list[str]) -> int:
    args = argv[1:]
    hashes_only = "--hashes-only" in args
    targets = [Path(a) for a in args if not a.startswith("--")]
    if not targets:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("用法: python tools/hash_methods.py <文件> [文件...]", file=sys.stderr)
        return 2

    missing = [p for p in targets if not p.is_file()]
    if missing:
        for p in missing:
            print(f"错误: 找不到文件 {p}", file=sys.stderr)
        return 2

    merged: dict = {}
    duplicates: list[str] = []
    for path in targets:
        for qualname, payload in collect(path).items():
            if qualname in merged:
                duplicates.append(f"  {qualname}: {merged[qualname][2]} ↔ {path}")
            else:
                merged[qualname] = (*payload, str(path))

    lines = (
        [
            f"{fp}  {name}" + (f"  {dec}" if dec else "")
            for name, (fp, dec, _s) in merged.items()
        ]
        if not hashes_only
        else [fp for fp, _d, _s in merged.values()]
    )
    for line in sorted(lines):
        print(line)

    if duplicates:
        print("\n错误: 以下方法名重复定义，MRO 会静默丢弃其中一个实现：", file=sys.stderr)
        for line in sorted(duplicates):
            print(line, file=sys.stderr)
        return 1

    print(f"\n# {len(merged)} 个函数/方法，来自 {len(targets)} 个文件", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
