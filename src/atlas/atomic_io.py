"""落盘写入的**原子/加锁实现单点**（wave4 并发轴 cc-1 + 可靠性轴 rb-1/3/8，#92 收敛先例）。

两条路径，一处实现，消费方只许调（不留第二把尺）：

- `append_line_locked(path, payload)`：**追加**一段字节到 JSONL——进程内 `threading.Lock`
  串行 + 跨进程排他文件锁（Windows `msvcrt` / POSIX `flock`）内**单次整行写**，`O_APPEND`
  保证写位置恒在 EOF。本实现原封取自 `recorder._append_line_locked`（runs.jsonl 是全仓
  唯一实测安全的追加器：裸 CRT 文本模式 `open("a").write()` 对照丢 36%、`os.open(O_APPEND)
  +os.write` 单次原子写零丢失——**单次原子写是唯一分水岭；锁是纵深防御**（防读-改-写
  交错，非逐条原子性），见 `docs/gaps/gap14-*` 与 cc-1 复现）。六条无锁追加路径
  （experience/agent/review/scheduling.state/explore）统一改走它。
- `append_text_locked(path, line, *, leading_break=False)`：单行文本追加的薄封装——
  payload 用 `os.linesep` 拼换行，与旧 `path.open("a", encoding="utf-8").write(line+"\\n")`
  的文本模式换行翻译**逐字节一致**（Windows CRLF / POSIX LF），只是加了锁；`leading_break`
  承接 #112 尾行补断行守卫（残行会把新记录黏成一条坏行）。runs.jsonl **不**走它：recorder
  传裸 `\\n`（既有约定，字节形态跨平台一致）。
- `atomic_write_text(path, text, *, encoding="utf-8")`：**整份重写**——写临时文件 + `fsync`
  + `os.replace` 原子替换。写中崩**不留半截文件**，读者永远只见旧份或新份（审核批准的唯一
  知识写路径 rb-1、回收清单 rb-3、storage_state rb-8 全改走它）。文本模式写，与旧
  `Path.write_text` / `open("w", encoding="utf-8")` 同换行翻译（默认路径逐字节不变）。
- `read_text_retry(path)`：读侧容忍 Windows 字节区间锁造成的**瞬态** `PermissionError`
  （cc-1 读侧配套，recon cc-2 面）。`append_line_locked` 锁在目标文件头部 1 字节，Windows
  上写锁会挡住并发读——并发读写同一 JSONL 的读侧（experience._read_queue / review.rows /
  scheduling.state.read_runs）用它重试；只重试 `PermissionError`、耗尽仍抛，绝不吞。
- `update_text_locked(path, transform)`：**锁内读-改-写**——同一把锁（进程内 + 跨进程）
  内完成「读全文 → `transform(old_text)` → 写回」。承接 w4-3：`append_draft` 的
  「同 id 合并」是天然 RMW，旧实现「锁外 `_read_queue` + 锁内写」在 6 线程竞争下读侧
  撞写锁、`read_text_retry` 150ms 预算耗尽 → `PermissionError` 逃出 → **工作线程死亡丢行**
  （verify3 实测 6.7% 失败）。读也必须进锁：本函数全程持锁，读与写同一临界区。
  写回**保 append 语义**：新文是旧文的「前插无变 + 尾部追加」时只写尾部（单次原子写，
  承接「单次原子写是分水岭」）；否则整份原地覆写（`lseek 0` + 写 + `ftruncate` + `fsync`）。

锁区间固定为**文件头部 1 字节**：互斥要求所有写入方用同一绝对区间（与 recorder 同区间=
同一把锁）；`O_APPEND` 下写恒落 EOF，与锁区间互不干扰。读侧**不取锁**——整行在锁内单次
写完，读侧最坏只见「新行还没出现」，且各读侧本就有残行容错（`update_text_locked` 的读
发生在锁内、用**同一个 fd**，故不受 Windows 读挡锁影响）。Windows 上纯读侧（无 fd 锁）
撞锁属另一轴（cc-2），本模块不改那部分读侧。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO, Callable, ContextManager, Iterable, Iterator, TextIO, TypeVar, overload

_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def replace_lone_surrogates(text: str) -> str:
    """Replace decoded JSON's invalid Unicode code points for report output."""
    return _LONE_SURROGATE.sub("\ufffd", text)

# 进程内串行：先经进程内 Lock 串行、再进跨进程文件锁。真机实测（verify3 变异）：
# 同进程不同 fd 的 msvcrt.locking 并发是**阻塞重试**（不是直接 EDEADLK），但重试粒度粗——
# 8 线程 × 50 追加：去掉进程内锁耗 7.1s，保留仅 0.43s（约 16×）；同 fd **重入**才 EDEADLK。
# 进程内锁把同进程竞争挡在文件锁之外（快且确定），跨进程互斥仍由文件锁给。
# 判据：tests/test_atomic_io.py::test_inproc_lock_serializes_threads_before_file_lock
# （移除 _INPROC_LOCK 即红）。
#
# **必须是 RLock 不能是 Lock**：`exclusive_file_lock`（cc-4 事务锁）在持锁期间会调用
# `append_text_locked`/`update_text_locked`（如审核塔「持塔锁 → 写决策留痕」）——同一线程
# 二次进入。普通 `threading.Lock` 会在这种嵌套下**自己死锁**；RLock 允许同线程重入、
# 跨线程仍严格串行（形态判据测跨线程并发进入数恒 1，重入不破坏它）。多路径 `exclusive_path_locks`
# 同线程依次取多把锁也依赖这一点。
_INPROC_LOCK = threading.RLock()

try:
    import msvcrt

    def _lock_exclusive(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def _release_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
except ImportError:   # 非 Windows
    import fcntl

    def _lock_exclusive(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _release_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """**按文件路径取同一把排他锁**（不读写该文件内容的调用方用）。

    与 `append_line_locked`/`update_text_locked` **同锁区间同实现**（文件头 1 字节、
    进程内 `_INPROC_LOCK` + 跨进程 msvcrt/flock）——因此它与这两个原语对**同一目标文件**
    完全互斥，可直接给「读-判断-写别处」这类跨文件事务当序列化闸（如 review 的
    「解析 pending 草稿 → 写知识库 → 改队列状态」三步：队列状态的改写本身走
    `atomic_io`，但**知识库写回与 resolve 之间**没有任何锁，两个进程可同时 resolve 到
    同一条 pending 各写各的知识）。

    **与 `update_text_locked` 的取舍**：后者是「锁内读-改-写**同一文件**」，适用面更窄却
    更强；本函数是「只借这把锁保护一段**跨多个文件**的事务」。两者共用同一把锁（同区间），
    所以「持 `exclusive_file_lock(p)` 期间调用 `update_text_locked(p)`」会**同 fd 重入
    EDEADLK**——事务体内不得再对同一路径调其它锁原语（单锁无嵌套是纪律，非缺陷）。

    Windows 上该锁会挡住并发读（见 `read_text_retry` 注释）——只在「已确定要独占该文件
    那一瞬间」持有，持有期短（一次知识写回的毫秒级）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o644)
    try:
        with _INPROC_LOCK:
            _lock_exclusive(fd)
            try:
                yield
            finally:
                try:
                    _release_lock(fd)
                except OSError:
                    pass   # 解锁失败不顶掉已落盘的证据；锁随 fd 关闭必然释放
    finally:
        os.close(fd)


@contextmanager
def exclusive_path_locks(paths: Iterable[Path]) -> Iterator[None]:
    """按**归一路径排序**依次取多把 `exclusive_file_lock`——多路径事务的死锁规避。

    两个进程若按不同次序取同一组锁就必然有死锁窗口（经典锁序问题）；固定「路径字符串
    升序」次序使任意双方取锁次序一致。同路径重复只取一次。**空集合直接放行**（无锁可持
    时保持旧行为零涟漪）；锁在异常时由各 `exclusive_file_lock` 的 finally 逆序释放。
    """
    unique = sorted({str(Path(p)) for p in paths})
    with ExitStack() as stack:
        for item in unique:
            stack.enter_context(exclusive_file_lock(Path(item)))
        yield


def append_line_locked(path: Path, payload: bytes) -> None:
    """进程内串行 + 跨进程排他锁，锁内整段一次追加；O_APPEND 保证写位置恒在 EOF。

    `payload` 由调用方给全字节（含换行）：本函数用 `O_BINARY` 关掉 CRT 的 `\\n→\\r\\n`
    翻译，原样落盘——换行形态归调用方（recorder 传裸 `\\n`；文本路径经
    `append_text_locked` 传 `os.linesep`）。
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o644)
    try:
        with _INPROC_LOCK:
            _lock_exclusive(fd)
            try:
                view = memoryview(payload)
                while view:                 # os.write 不承诺一次写全，短写循环补齐（仍在锁内）
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                try:
                    _release_lock(fd)
                except OSError:
                    pass   # 解锁失败不顶掉已落盘的证据；锁随 fd 关闭必然释放
    finally:
        os.close(fd)


def append_text_locked(path: Path, line: str, *, leading_break: bool = False) -> None:
    """单行 JSONL 文本原子追加（换行 `os.linesep`，与旧文本模式写逐字节一致）。

    `leading_break=True` 先在行前补一个换行（承接 #112：上一轮腰斩留下无换行尾的残行时，
    新记录独占一行必被读回，不被读侧的「跳过残行」连坐）。
    """
    text = ("\n" if leading_break else "") + line + "\n"
    append_line_locked(Path(path), text.replace("\n", os.linesep).encode("utf-8"))


def update_text_locked(path: Path, transform, *, encoding: str = "utf-8") -> None:
    """**锁内读-改-写**（唯一实现，w4-3）：同一把锁内完成「读全文 → transform → 写回」。

    `transform(old_text: str) -> str | None`：返回 None = 不改（不落盘）；返回 str = 新全文。

    **为什么读也必须进锁**（verify3 实测真竞态，非抖动）：`append_draft` 的同 id 合并是
    天然读-改-写；旧实现「锁外 `_read_queue` + 锁内写」在 6 线程竞争下读侧撞写锁、
    `read_text_retry` 3×50ms 预算耗尽 → `PermissionError` 逃出 → **工作线程死亡、丢行**
    （循环 150 次实测 10 次失败 = 6.7%）。读与写必须在同一临界区内——本函数全程持锁
    （同进程 `_INPROC_LOCK` + 跨进程文件锁都成立）。

    **写回保 append 语义**：新文是旧文的「前插不变 + 尾部追加」（`new.startswith(old)`）时
    只把尾段单次原子追加（承接「单次原子写是分水岭」）；否则整份原地覆写
    （`lseek 0` + 写 + `ftruncate` + `fsync`）。持锁下**不能**用 tmp+replace——Windows 上
    目标文件存在任何打开 fd 时 `os.replace` 报 WinError 5（真机实测），而锁本身需要一个
    打开 fd。读经**同一个 fd**、在锁内进行，故不受 Windows「写锁挡并发读」影响。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o644)
    try:
        with _INPROC_LOCK:
            _lock_exclusive(fd)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                chunks = []
                while True:                       # 读全文（锁内、同一个 fd）
                    block = os.read(fd, 1 << 16)
                    if not block:
                        break
                    chunks.append(block)
                old_bytes = b"".join(chunks)
                try:
                    old_text = old_bytes.decode(encoding)
                except UnicodeDecodeError:        # #112：腰斩坏字节 replace 读入，残行自然跳过
                    old_text = old_bytes.decode(encoding, errors="replace")
                new_text = transform(old_text)
                if new_text is None:
                    return
                new_bytes = new_text.encode(encoding)
                if new_bytes[:len(old_bytes)] == old_bytes:
                    view = memoryview(new_bytes[len(old_bytes):])   # 纯追加：单次原子写尾段
                    os.lseek(fd, len(old_bytes), os.SEEK_SET)
                else:                                                # 整份原地覆写
                    view = memoryview(new_bytes)
                    os.lseek(fd, 0, os.SEEK_SET)
                while view:                       # os.write 不承诺一次写全，短写循环补齐（仍在锁内）
                    view = view[os.write(fd, view):]
                os.ftruncate(fd, len(new_bytes))
                os.fsync(fd)
            finally:
                try:
                    _release_lock(fd)
                except OSError:
                    pass   # 解锁失败不顶掉已落盘的证据；锁随 fd 关闭必然释放
    finally:
        os.close(fd)


@overload
def atomic_output(path: Path, *, encoding: str = "utf-8") -> ContextManager[TextIO]: ...


@overload
def atomic_output(path: Path, *, encoding: None) -> ContextManager[BinaryIO]: ...


@contextmanager
def atomic_output(path: Path, *, encoding: str | None = "utf-8"):
    """在目标目录用独立临时文件写，刷盘并关闭后再原子替换。

    每个写者独占一个临时文件，避免并发写者共享固定 .tmp，覆盖彼此缓冲区或清理彼此
    临时文件。临时文件只允许当前用户访问，未完成输出不暴露给读者。并发写同一目标，
    最后完成替换者生效；需要读-改-写事务的调用方仍应另外加锁。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    options = {"mode": "wb"} if encoding is None else {"mode": "w", "encoding": encoding}
    stream = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".atlas-write-", suffix=".tmp", delete=False, **options
    )
    tmp = Path(stream.name)
    try:
        with stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass   # 清理失败不掩盖原始写入异常
        raise


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """整份文本原子写（保持文本模式换行规则）。"""
    with atomic_output(path, encoding=encoding) as stream:
        stream.write(text)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """整份二进制原子写，不改变内容字节。"""
    with atomic_output(path, encoding=None) as stream:
        stream.write(data)


_READ_RETRY_ATTEMPTS = 3
_READ_RETRY_DELAY_S = 0.05


# JSONL 读侧的**编码口径单点**：`utf-8-sig`（无 BOM 时与 `utf-8` 逐字节等价）。
# 为什么不用裸 `utf-8`（2026-11-23 实测）：Windows 上「记事本旧版另存为 UTF-8」会写 BOM，
# 于是文件首行变成 `\ufeff{"id":…}` → `json.loads` 抛 `JSONDecodeError` → 各读侧按
# 「残行跳过」**静默丢弃第一行**。实测 `experience_drafts.jsonl` 带 BOM 时审核塔只看到
# 2 条草稿里的 1 条（不是解析崩，是那条草稿从此不存在）；`runs.jsonl` 同形态则会让
# summary/allure/report 少一整条 run，而三处都「看起来正常工作」。
# `config.py` 早就为 `.env` 付过这笔学费（`utf-8-sig` + 先看 BOM 字节），此处是同一现实。
_BOM_SAFE_ENCODING = "utf-8-sig"


def iter_jsonl_lines(path: Path) -> Iterator[str]:
    """逐行读 JSONL，共用 BOM 与锁重试口径，坏 UTF-8 字节用替换符保留证据。

    文件头是唯一被写者锁住的字节，连开文件和第一次读均重试；随后按普通文本行
    迭代（CRLF/LF/CR），避免 str.splitlines() 把字符串内合法的 U+2028 当成记录边界。
    """
    with _retry_permission(lambda: Path(path).open(
        encoding=_BOM_SAFE_ENCODING, errors="replace"
    )) as stream:
        first = _retry_permission(stream.readline)
        if first:
            yield first
        yield from stream


def read_jsonl_text(path: Path) -> str:
    """读一行一 JSON 的文本文件：**BOM 安全** + 瞬态锁重试 + 坏字节回落 replace。

    三个读侧纪律合成一处（判据单点，#92）：`experience._read_queue` / `review.rows` /
    `reporting`（含 `export_runlog`/`summarize`/`allure` 三消费方）/ `review_code` 基线 /
    `scheduling.state.read_runs` 此前各自抄一份 `try: read_text_retry(...) except
    UnicodeDecodeError: …errors="replace"`——五份里改一份就漂移。

    取向纪律（不吞）：只重试 `PermissionError`（Windows 字节区间锁的毫秒级瞬态）；
    `UnicodeDecodeError` 不重试、直接回落 `errors="replace"`（坏字节是确定事实，重试无用，
    残行随后由各处「解析失败即跳过并计数」接住）；其余异常原样传播。
    """
    try:
        return read_text_retry(path, encoding=_BOM_SAFE_ENCODING)
    except UnicodeDecodeError:
        return read_text_retry(path, encoding=_BOM_SAFE_ENCODING, errors="replace")


# JSON **对象/配置文件**读侧的编码口径单点。与 JSONL 侧同取向（`utf-8-sig`），但**不做**
# `errors="replace"` 回落——这点差异是刻意的，不是漏统一：
#
#   JSONL 一行坏字节只毁一行，残行由各读侧「解析失败即跳过并计数」接住，信息损失可见；
#   而一个 JSON **对象**文件（契约/知识/overlay/族表/配置）用 replace 读进来，会把坏字节
#   变成一个合法的 U+FFFD 字符并**照样通过 `json.loads`** —— 于是错误的数据被当成正确配置
#   消费，没有任何报错。JSON 是契约文件，必须精确或大声失败，所以这里只重试锁、不替换字节。
#
# 为什么必须 `utf-8-sig`（2026-11-24 实测）：**BOM 是合法 UTF-8 字节**（EF BB BF），裸
# `encoding="utf-8"` 读它**不会**抛 `UnicodeDecodeError`，只会把 `\ufeff` 留在文本首位，
# 然后 `json.loads` 抛 `JSONDecodeError: Unexpected UTF-8 BOM`。后果分两族，都比「崩」更坏：
#   ①裸崩族（overlay/contracts/review_code/creators）：rc 2 或整条契约链被顶掉；
#   ②**静默降级族**（knowledge/ui_family/devops_sync/legacy_fast 规则）：那些地方本就有
#     `except (OSError, JSONDecodeError, UnicodeDecodeError): return None/{}` 兜底，BOM 撞进去
#     变成「文件不存在」——知识命中消失、族表回退内置、allure 结果被计入 skipped，
#     报告照常产出且**看起来正常**。这类缺口没有任何症状，只有结论悄悄变错。
#
# 判据单点（#92）：所有「读一个 JSON 对象文件」的地方只许调 `read_json_file`，不再各写
# `json.loads(path.read_text(…utf-8…))`（真写法故意不写全，以免被 sources 守卫当违规命中）——
# 那份写法在 Windows + PowerShell/记事本产物上必错，且每抄一份就多一个回潮口。
# 守卫：`tests/test_json_bom_read_sites.py`。
_JSON_READ_ENCODING = "utf-8-sig"


def read_json_text(path: Path) -> str:
    """读 JSON 对象文件的文本：**BOM 安全** + 瞬态锁重试；坏字节**不**替换（见上方口径）。"""
    return read_text_retry(Path(path), encoding=_JSON_READ_ENCODING)


def read_json_file(path: Path):
    """读一个 JSON 对象文件并解析：全仓「读 JSON 文件」的唯一入口。

    解析失败（`JSONDecodeError` / `UnicodeDecodeError`）**原样抛出**，由各调用方按自己的
    契约处置（有的转 ValueError、有的回退下一个来源、有的直接终止）——本函数不替调用方
    决定，更不捕获后返回空值（那正是上面 ② 类静默降级的成因）。
    """
    return json.loads(read_json_text(path))


def read_text_retry(path: Path, *, encoding: str = "utf-8", errors: str | None = None) -> str:
    """读文本，容忍 Windows 字节区间锁造成的**瞬态** `PermissionError`（cc-1 读侧配套）。

    为什么需要：`append_line_locked` 把锁加在**目标文件头部 1 字节**（与 recorder 同区间
    = 同一把锁）。Windows 的 `msvcrt` 字节区间锁会挡住其他进程对该字节区的**读取**，
    而读侧从字节 0 起读整文件——锁持有期间并发读报 `PermissionError`（POSIX `flock` 是
    咨询锁不挡读，无此问题）。锁持有是**一次整行写的毫秒级瞬态**，撞锁重试即过。

    取向纪律（不吞）：只重试 `PermissionError`，其余异常原样传播；重试耗尽仍抛（极端长
    锁持有不静默吞，如实报错）。POSIX 上恒一次成功、零行为变化。仅三处并发读写同一
    JSONL 的读侧（experience._read_queue / review.rows / scheduling.state.read_runs）用它。
    """
    path = Path(path)
    return _retry_permission(lambda: path.read_text(encoding=encoding, errors=errors))


_T = TypeVar("_T")


def _retry_permission(operation: Callable[[], _T]) -> _T:
    for attempt in range(_READ_RETRY_ATTEMPTS):
        try:
            return operation()
        except PermissionError:
            if attempt == _READ_RETRY_ATTEMPTS - 1:
                raise
            time.sleep(_READ_RETRY_DELAY_S)
    raise AssertionError("unreachable")
