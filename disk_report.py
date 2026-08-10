#!/usr/bin/env python3
"""
磁盘占用分析器（macOS / 只读）

功能：
  1. 扫描指定根目录（默认 ~），统计每个目录的实际磁盘占用
  2. 输出 Top 大目录 / Top 大文件
  3. 按已知规则识别"可清理类别"（缓存、构建产物、包管理器缓存等），给出删除建议
  4. 生成可直接复制执行的清理命令

本脚本 **不会删除任何文件**，只做只读扫描和建议输出。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def human(n: int) -> str:
    """字节数转人类可读字符串。"""
    step = 1024.0
    for unit in ("B", "K", "M", "G", "T"):
        if abs(n) < step:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= step
    return f"{n:.1f}P"


def parse_size(s: str) -> int:
    """解析 '500M' / '2G' 这类阈值参数。"""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([BKMGT]?)B?\s*", s, re.I)
    if not m:
        raise argparse.ArgumentTypeError(f"无法解析大小: {s}")
    mult = {"": 1, "B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    return int(float(m.group(1)) * mult[m.group(2).upper()])


def days_since(ts: float) -> int:
    return int((time.time() - ts) / 86400)


# ---------------------------------------------------------------------------
# 扫描核心
# ---------------------------------------------------------------------------

# 扫描时整体跳过的路径：这些要么是系统挂载点，要么会导致无限递归/重复计数
SKIP_DIRS = {
    "/System/Volumes",
    "/Volumes",
    "/private/var/vm",       # 交换文件，不可删
    "/.Spotlight-V100",
    "/.fseventsd",
}

# 这些目录不再深入递归，只累计整体大小（内部结构对结论没有意义，且文件数巨大）
# 匹配的是目录名，命中后作为一个整体统计
OPAQUE_DIR_NAMES = {
    "node_modules",
    ".git",
    "Photos Library.photoslibrary",
    "Library.photoslibrary",
    ".venv",
    "venv",
    "site-packages",
}


@dataclass
class DirStat:
    """单个目录的统计结果。"""
    path: str
    total: int = 0          # 含子目录的总大小
    own: int = 0            # 仅本目录直属文件的大小
    files: int = 0          # 含子目录的文件总数
    mtime: float = 0.0      # 目录内最新文件的 mtime


@dataclass
class FileEntry:
    path: str
    size: int
    mtime: float


@dataclass
class ScanResult:
    dirs: dict[str, DirStat] = field(default_factory=dict)
    big_files: list[FileEntry] = field(default_factory=list)
    errors: int = 0
    scanned_files: int = 0
    root: str = ""


def scan(root: str, big_file_threshold: int, follow_symlinks: bool = False) -> ScanResult:
    """自底向上遍历目录树，统计每个目录的实际占用。

    用 os.scandir 手写递归而非 os.walk，因为需要 st_blocks（实际磁盘块）
    而不是 st_size（逻辑大小）——稀疏文件和 APFS 克隆会让两者差别很大。
    同时通过 st_ino 去重硬链接，避免同一份数据被计数多次。
    """
    result = ScanResult(root=root)
    seen_inodes: set[tuple[int, int]] = set()

    def walk(path: str, depth: int) -> DirStat:
        stat = DirStat(path=path)
        result.dirs[path] = stat

        # 不透明目录：整体统计，不再往下展开
        opaque = os.path.basename(path) in OPAQUE_DIR_NAMES

        try:
            entries = list(os.scandir(path))
        except (PermissionError, OSError):
            result.errors += 1
            return stat

        for entry in entries:
            try:
                if entry.is_symlink() and not follow_symlinks:
                    continue

                if entry.is_dir(follow_symlinks=follow_symlinks):
                    if entry.path in SKIP_DIRS:
                        continue
                    if opaque:
                        # 仍要统计大小，只是不在报告里单独列出子目录
                        sub = walk_silent(entry.path)
                        stat.total += sub[0]
                        stat.files += sub[1]
                        stat.mtime = max(stat.mtime, sub[2])
                    else:
                        sub = walk(entry.path, depth + 1)
                        stat.total += sub.total
                        stat.files += sub.files
                        stat.mtime = max(stat.mtime, sub.mtime)
                else:
                    st = entry.stat(follow_symlinks=False)
                    key = (st.st_dev, st.st_ino)
                    if st.st_nlink > 1:
                        if key in seen_inodes:
                            continue
                        seen_inodes.add(key)
                    size = st.st_blocks * 512
                    stat.own += size
                    stat.total += size
                    stat.files += 1
                    stat.mtime = max(stat.mtime, st.st_mtime)
                    result.scanned_files += 1
                    if size >= big_file_threshold:
                        result.big_files.append(
                            FileEntry(entry.path, size, st.st_mtime)
                        )
            except (PermissionError, OSError):
                result.errors += 1
                continue

        return stat

    def walk_silent(path: str) -> tuple[int, int, float]:
        """统计不透明目录的大小，不往 result.dirs 里登记子目录。"""
        total = 0
        files = 0
        newest = 0.0
        stack = [path]
        while stack:
            cur = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except (PermissionError, OSError):
                result.errors += 1
                continue
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    else:
                        st = entry.stat(follow_symlinks=False)
                        key = (st.st_dev, st.st_ino)
                        if st.st_nlink > 1:
                            if key in seen_inodes:
                                continue
                            seen_inodes.add(key)
                        total += st.st_blocks * 512
                        files += 1
                        newest = max(newest, st.st_mtime)
                        result.scanned_files += 1
                except (PermissionError, OSError):
                    result.errors += 1
        return total, files, newest

    walk(os.path.realpath(root), 0)
    return result


# ---------------------------------------------------------------------------
# 清理规则
# ---------------------------------------------------------------------------

# 风险等级
SAFE = "安全"        # 纯缓存，删了会自动重建，最多下次变慢
CHECK = "需确认"      # 大概率没用，但可能包含你还需要的东西
CAREFUL = "谨慎"      # 可能是唯一副本 / 删了要重新下载很久


@dataclass
class Rule:
    """一条清理规则。

    glob 相对于扫描根目录；命中的目录会被归入同一个类别汇总。
    """
    category: str
    globs: list[str]
    risk: str
    why: str                  # 这是什么、为什么能删
    command: str | None = None  # 推荐的清理命令（比 rm -rf 更优的官方命令）
    keep_recent_days: int = 0   # 若目录内容近 N 天被动过，提示可能仍在使用


RULES: list[Rule] = [
    Rule(
        category="Xcode 派生数据与归档",
        globs=[
            "Library/Developer/Xcode/DerivedData",
            "Library/Developer/Xcode/Archives",
            "Library/Developer/Xcode/iOS DeviceSupport",
            "Library/Developer/Xcode/watchOS DeviceSupport",
            "Library/Developer/CoreSimulator/Caches",
        ],
        risk=SAFE,
        why="Xcode 编译中间产物和旧设备符号表，删除后重新编译即可重建",
        command="rm -rf ~/Library/Developer/Xcode/DerivedData/*",
    ),
    Rule(
        category="iOS 模拟器（旧运行时/设备）",
        globs=["Library/Developer/CoreSimulator/Devices"],
        risk=CHECK,
        why="模拟器设备镜像，每个可占数 GB；不用的旧版本可整个删掉",
        command="xcrun simctl delete unavailable",
    ),
    Rule(
        category="Docker 虚拟磁盘",
        globs=[
            "Library/Containers/com.docker.docker/Data/vms",
            "Library/Containers/com.docker.docker/Data/vm-data",
            ".docker/desktop",
            ".colima",
            ".lima",
        ],
        risk=CHECK,
        why="Docker/Colima 的虚拟磁盘只增不减，即使删了镜像文件也不缩小",
        command="docker system prune -a --volumes   # 先清理，再在 Docker Desktop 里 Reset disk image 才能真正回收",
    ),
    Rule(
        category="npm / yarn / pnpm 缓存",
        globs=[
            ".npm/_cacache",
            "Library/Caches/Yarn",
            "Library/pnpm/store",
            ".pnpm-store",
            ".bun/install/cache",
            ".yarn/berry/cache",
        ],
        risk=SAFE,
        why="包管理器下载缓存，删除后下次 install 重新下载",
        command="npm cache clean --force; yarn cache clean; pnpm store prune",
    ),
    Rule(
        category="node_modules（各项目）",
        globs=["**/node_modules"],
        risk=CHECK,
        why="可由 package.json 重装；长期不动的老项目最值得清",
        command="# 清理 90 天未修改的项目：\n"
                "find ~ -name node_modules -type d -prune -mtime +90 -print",
        keep_recent_days=30,
    ),
    Rule(
        category="Python 缓存与虚拟环境",
        globs=[
            "Library/Caches/pip",
            ".cache/pip",
            ".cache/uv",
            "Library/Caches/pypoetry",
            "**/.venv",
            "**/__pycache__",
        ],
        risk=CHECK,
        why="pip/uv 下载缓存可安全删；.venv 可由 requirements 重建",
        command="pip cache purge; uv cache clean",
        keep_recent_days=30,
    ),
    Rule(
        category="Rust / Go / Java 构建产物",
        globs=[
            ".cargo/registry",
            "**/target/debug",
            "**/target/release",
            "go/pkg/mod",
            ".gradle/caches",
            ".m2/repository",
            "Library/Caches/CocoaPods",
        ],
        risk=CHECK,
        why="依赖缓存与编译产物，重新构建可恢复（但会重新下载，耗时）",
        command="cargo cache -a 2>/dev/null; go clean -modcache; ./gradlew clean",
    ),
    Rule(
        category="Homebrew 缓存",
        globs=["Library/Caches/Homebrew"],
        risk=SAFE,
        why="已安装软件包的下载缓存，无保留价值",
        command="brew cleanup --prune=all",
    ),
    Rule(
        category="浏览器缓存",
        globs=[
            "Library/Caches/Google/Chrome",
            "Library/Caches/com.apple.Safari",
            "Library/Caches/Firefox",
            "Library/Application Support/Google/Chrome/*/Service Worker",
        ],
        risk=SAFE,
        why="浏览器磁盘缓存，删除后页面首次加载变慢，不影响登录状态",
    ),
    Rule(
        category="应用通用缓存（~/Library/Caches）",
        globs=["Library/Caches"],
        risk=SAFE,
        why="各应用缓存的总目录，可整体清空；应用会自行重建",
        command="rm -rf ~/Library/Caches/*",
    ),
    Rule(
        category="容器化应用数据（~/Library/Containers）",
        globs=["Library/Containers"],
        risk=CAREFUL,
        why="沙盒应用的数据目录，含缓存也含真实数据，需逐个应用判断",
    ),
    Rule(
        category="iOS 设备备份",
        globs=["Library/Application Support/MobileSync/Backup"],
        risk=CAREFUL,
        why="iPhone/iPad 本地备份，常有数十 GB；确认已有 iCloud 备份再删",
    ),
    Rule(
        category="邮件与消息附件",
        globs=["Library/Mail", "Library/Messages"],
        risk=CAREFUL,
        why="本地邮件与 iMessage 归档，删除会丢历史记录",
    ),
    Rule(
        category="废纸篓",
        globs=[".Trash"],
        risk=SAFE,
        why="已删除文件，清空即真正释放空间",
        command="rm -rf ~/.Trash/*",
    ),
    Rule(
        category="日志与崩溃报告",
        globs=["Library/Logs", "Library/Application Support/CrashReporter"],
        risk=SAFE,
        why="历史日志，除非正在排查问题否则无需保留",
        command="rm -rf ~/Library/Logs/*",
    ),
    Rule(
        category="下载目录",
        globs=["Downloads"],
        risk=CHECK,
        why="通常堆积大量一次性文件（安装包、压缩包），按需清理",
    ),
    Rule(
        category="AI / 模型权重",
        globs=[
            ".cache/huggingface",
            ".ollama/models",
            ".cache/lm-studio",
            "Library/Caches/llama.cpp",
        ],
        risk=CHECK,
        why="模型权重单个可达数十 GB，删除后需重新下载",
        command="ollama list   # 逐个 ollama rm <model>",
    ),
    Rule(
        category="虚拟机镜像",
        globs=[
            "Virtual Machines.localized",
            "Parallels",
            "VirtualBox VMs",
            "Library/Containers/com.utmapp.UTM",
        ],
        risk=CAREFUL,
        why="虚拟机磁盘镜像，动辄数十 GB，删除不可恢复",
    ),
    Rule(
        category="云盘本地副本",
        globs=[
            "Library/CloudStorage",
            "Dropbox",
            "Google Drive",
            "OneDrive",
        ],
        risk=CHECK,
        why="云端已有副本，可改为「仅在线」模式释放本地空间（不要直接 rm）",
        command="# 在对应客户端里设置为按需下载 / Free up space，不要用 rm",
    ),
    Rule(
        category="Time Machine 本地快照",
        globs=[],  # 不在文件系统中可见，单独检测
        risk=SAFE,
        why="APFS 本地快照占用可观空间，且不会出现在任何目录统计里",
        command="tmutil listlocalsnapshots /   # 然后 sudo tmutil deletelocalsnapshots <日期>",
    ),
]


def match_rules(result: ScanResult) -> list[tuple[Rule, list[DirStat]]]:
    """把扫描到的目录归入规则类别。

    同一个目录可能匹配多条规则（如 Library/Caches 与其子目录），
    这里让更具体的规则优先，避免大小被重复计入两个类别。
    """
    root = Path(result.root)
    claimed: set[str] = set()
    matched: list[tuple[Rule, list[DirStat]]] = []

    # 规则按 glob 具体程度排序：路径段更多、不含通配符的更具体
    def specificity(rule: Rule) -> int:
        if not rule.globs:
            return 999
        return -max(
            len(Path(g).parts) - (10 if "*" in g else 0) for g in rule.globs
        )

    for rule in sorted(RULES, key=specificity):
        hits: list[DirStat] = []
        for glob in rule.globs:
            for path in root.glob(glob):
                p = str(path)
                stat = result.dirs.get(p)
                if stat is None or stat.total == 0:
                    continue
                # 已被更具体的规则认领过，或其祖先已被认领
                if p in claimed or any(
                    p.startswith(c + os.sep) for c in claimed
                ):
                    continue
                hits.append(stat)
        if hits:
            for h in hits:
                claimed.add(h.path)
            hits.sort(key=lambda d: d.total, reverse=True)
            matched.append((rule, hits))

    matched.sort(key=lambda m: sum(d.total for d in m[1]), reverse=True)
    return matched


# ---------------------------------------------------------------------------
# 系统级检查（不在用户目录里，但常是"空间去哪了"的答案）
# ---------------------------------------------------------------------------

def check_snapshots() -> tuple[int, list[str]]:
    """APFS 本地快照：占用空间但不出现在任何目录统计中。"""
    try:
        out = subprocess.run(
            ["tmutil", "listlocalsnapshots", "/"],
            capture_output=True, text=True, timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0, []
    snaps = [l.strip() for l in out.splitlines() if "com.apple.TimeMachine" in l]
    return len(snaps), snaps


def check_purgeable() -> str | None:
    """系统报告的"可清除空间"（Purgeable）。"""
    try:
        out = subprocess.run(
            ["diskutil", "info", "/System/Volumes/Data"],
            capture_output=True, text=True, timeout=20,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if "Purgeable" in line or "Container Free Space" in line:
            return line.strip()
    return None


def disk_usage() -> tuple[int, int, int]:
    st = os.statvfs("/System/Volumes/Data")
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return total, total - free, free


# ---------------------------------------------------------------------------
# 报告输出
# ---------------------------------------------------------------------------

BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
YEL = "\033[33m"
GRN = "\033[32m"
CYA = "\033[36m"
RST = "\033[0m"

RISK_COLOR = {SAFE: GRN, CHECK: YEL, CAREFUL: RED}


def no_color() -> None:
    global BOLD, DIM, RED, YEL, GRN, CYA, RST
    BOLD = DIM = RED = YEL = GRN = CYA = RST = ""
    RISK_COLOR.update({SAFE: "", CHECK: "", CAREFUL: ""})


def rel(path: str, root: str) -> str:
    """把绝对路径压成 ~/xxx 形式，便于阅读。"""
    home = os.path.expanduser("~")
    if path.startswith(home):
        return "~" + path[len(home):]
    return path


def print_header(result: ScanResult, elapsed: float) -> None:
    total, used, free = disk_usage()
    pct = used / total * 100
    bar_w = 40
    filled = int(bar_w * used / total)
    color = RED if pct >= 90 else (YEL if pct >= 75 else GRN)

    print(f"\n{BOLD}磁盘占用分析{RST}  {DIM}扫描 {rel(result.root, result.root)}"
          f" · {result.scanned_files:,} 个文件 · {elapsed:.1f}s{RST}")
    print(f"\n  {color}{'█' * filled}{DIM}{'░' * (bar_w - filled)}{RST}"
          f"  {color}{pct:.1f}%{RST}")
    print(f"  已用 {BOLD}{human(used)}{RST} / {human(total)}"
          f"   剩余 {color}{human(free)}{RST}")
    if result.errors:
        print(f"  {DIM}（{result.errors} 个路径因权限跳过）{RST}")


def print_top_dirs(result: ScanResult, n: int, min_size: int) -> None:
    root = result.root
    print(f"\n{BOLD}▸ 占用最大的目录{RST} "
          f"{DIM}（已排除父子重复，只显示自身或直属子目录贡献的大头）{RST}\n")

    # 只保留"有意义"的目录：排除那些大小几乎完全等于单个子目录的中间层
    candidates = []
    for path, stat in result.dirs.items():
        if stat.total < min_size or path == root:
            continue
        children = [
            d for d in result.dirs.values()
            if os.path.dirname(d.path) == path
        ]
        if children:
            biggest = max(c.total for c in children)
            # 若 95% 以上的大小来自单个子目录，这层是"过路目录"，跳过
            if biggest / stat.total > 0.95:
                continue
        candidates.append(stat)

    candidates.sort(key=lambda d: d.total, reverse=True)
    for stat in candidates[:n]:
        age = days_since(stat.mtime) if stat.mtime else -1
        age_s = f"{age}天前" if age >= 0 else "?"
        aged = DIM if age > 180 else ""
        print(f"  {BOLD}{human(stat.total):>7}{RST}  {rel(stat.path, root)}")
        print(f"  {DIM}{'':>7}   {stat.files:,} 文件 · 最近修改 {aged}{age_s}{RST}{DIM}{RST}")


def print_big_files(result: ScanResult, n: int) -> None:
    if not result.big_files:
        return
    result.big_files.sort(key=lambda f: f.size, reverse=True)
    print(f"\n{BOLD}▸ 占用最大的单个文件{RST}\n")
    for f in result.big_files[:n]:
        age = days_since(f.mtime)
        aged = DIM if age > 180 else ""
        print(f"  {BOLD}{human(f.size):>7}{RST}  {rel(f.path, result.root)}"
              f"  {aged}{DIM}({age}天前){RST}")


def print_suggestions(result: ScanResult, matched: list[tuple[Rule, list[DirStat]]],
                      min_size: int) -> int:
    print(f"\n{BOLD}▸ 删除建议{RST} {DIM}（按可释放空间排序）{RST}")

    total_safe = 0
    shown = 0
    for rule, hits in matched:
        size = sum(d.total for d in hits)
        if size < min_size:
            continue
        shown += 1
        color = RISK_COLOR[rule.risk]
        if rule.risk == SAFE:
            total_safe += size

        print(f"\n  {BOLD}{human(size):>7}{RST}  {BOLD}{rule.category}{RST}"
              f"  {color}[{rule.risk}]{RST}")
        print(f"  {'':>7}  {DIM}{rule.why}{RST}")

        for h in hits[:4]:
            age = days_since(h.mtime) if h.mtime else -1
            note = ""
            if rule.keep_recent_days and 0 <= age <= rule.keep_recent_days:
                note = f" {YEL}← {age}天内动过，可能仍在用{RST}"
            print(f"  {'':>7}    {human(h.total):>7}  {rel(h.path, result.root)}"
                  f"{DIM} ({age}天前){RST}{note}")
        if len(hits) > 4:
            rest = sum(d.total for d in hits[4:])
            print(f"  {'':>7}    {DIM}… 另有 {len(hits) - 4} 处，共 {human(rest)}{RST}")

        if rule.command:
            for line in rule.command.split("\n"):
                print(f"  {'':>7}  {CYA}$ {line}{RST}")

    if shown == 0:
        print(f"\n  {DIM}没有匹配到超过 {human(min_size)} 的已知可清理类别。{RST}")
    return total_safe


def print_system_checks() -> None:
    print(f"\n{BOLD}▸ 目录统计之外的占用{RST} {DIM}（这部分不会出现在上面的扫描里）{RST}\n")

    count, snaps = check_snapshots()
    if count:
        print(f"  {YEL}APFS 本地快照：{count} 个{RST}")
        print(f"  {DIM}Time Machine 的本地快照会占用真实空间，但任何目录统计都看不到它。{RST}")
        print(f"  {DIM}这常常是「删了很多文件但空间没释放」的原因。{RST}")
        for s in snaps[:5]:
            print(f"  {DIM}    {s}{RST}")
        print(f"  {CYA}$ tmutil listlocalsnapshots /{RST}")
        print(f"  {CYA}$ sudo tmutil deletelocalsnapshots <上面列出的日期>{RST}")
        print(f"  {CYA}$ sudo tmutil thinlocalsnapshots / 999999999999 4   "
              f"# 或让系统一次性瘦身{RST}")
    else:
        print(f"  {GRN}无 APFS 本地快照{RST}")

    purge = check_purgeable()
    if purge:
        print(f"\n  {DIM}{purge}{RST}")

    print(f"\n  {DIM}其他常见的「看不见的占用」：{RST}")
    print(f"  {DIM}  · /private/var/vm 交换文件（重启释放，不要手动删）{RST}")
    print(f"  {DIM}  · Docker 虚拟磁盘（删镜像不缩容，需 Reset disk image）{RST}")
    print(f"  {DIM}  · iCloud 已下载副本（在 访达 → iCloud 云盘 里「移除下载」）{RST}")


def print_footer(total_safe: int) -> None:
    print(f"\n{BOLD}▸ 结论{RST}\n")
    if total_safe:
        print(f"  仅清理标记为 {GRN}[安全]{RST} 的类别，预计可释放 "
              f"{BOLD}{human(total_safe)}{RST}。")
    print(f"  {DIM}标记 [需确认] 的请先看清单里的路径；[谨慎] 的建议逐个手动处理。{RST}")
    print(f"\n  {DIM}本脚本不会删除任何文件。上面的命令需要你自己复制执行。{RST}\n")


# ---------------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(
        description="分析磁盘占用并给出删除建议（只读，不会删除任何文件）",
    )
    p.add_argument("root", nargs="?", default=os.path.expanduser("~"),
                   help="扫描根目录，默认为用户主目录")
    p.add_argument("-n", "--top", type=int, default=20,
                   help="Top 列表显示条数（默认 20）")
    p.add_argument("--min-size", type=parse_size, default=parse_size("500M"),
                   help="报告中忽略小于此值的项（默认 500M）")
    p.add_argument("--big-file", type=parse_size, default=parse_size("200M"),
                   help="单文件列表的大小阈值（默认 200M）")
    p.add_argument("--no-color", action="store_true", help="禁用彩色输出")
    p.add_argument("--no-system-check", action="store_true",
                   help="跳过快照等系统级检查")
    args = p.parse_args()

    if args.no_color or not sys.stdout.isatty():
        no_color()

    root = os.path.realpath(os.path.expanduser(args.root))
    if not os.path.isdir(root):
        print(f"错误：{root} 不是目录", file=sys.stderr)
        return 1

    print(f"{DIM}正在扫描 {root} …{RST}", file=sys.stderr)
    t0 = time.time()
    result = scan(root, args.big_file)
    elapsed = time.time() - t0

    print_header(result, elapsed)
    print_top_dirs(result, args.top, args.min_size)
    print_big_files(result, args.top)
    matched = match_rules(result)
    total_safe = print_suggestions(result, matched, args.min_size)
    if not args.no_system_check:
        print_system_checks()
    print_footer(total_safe)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        sys.exit(130)
