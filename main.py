#!/bin/python3
import argparse
import json
import os
import sys
import threading
import time
from os import PathLike

# Windows 中文系统默认代码页为 GBK, rich 输出边框/方块字符 (如 ░) 时会触发
# UnicodeEncodeError, 这里在导入 rich 前将控制台切换到 UTF-8 并启用 VT 处理
if sys.platform == "win32":
    os.system("")  # 启用 ANSI VT 处理, 使 rich 走现代终端渲染而非 legacy win32 渲染
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def parse_args() -> argparse.Namespace:
    """解析命令行参数, 支持非交互 / 批量运行"""
    parser = argparse.ArgumentParser(
        prog="CxKitty",
        description="超星学习通答题姬 — 支持命令行参数进行非交互 / 批量运行",
    )
    parser.add_argument(
        "-a",
        "--account",
        type=int,
        metavar="序号",
        help="按序号选择会话账号 (与交互界面序号一致), 省略则交互选择",
    )
    parser.add_argument(
        "--puid",
        metavar="PUID",
        help="按 puid 选择会话账号 (比序号稳定, 新增账号不会导致选错), 优先于 --account",
    )
    parser.add_argument(
        "-c",
        "--course",
        metavar="选择语句",
        help="课程选择语句, 同交互输入, 支持逗号分隔多课程/范围/id/考试, "
        '如 "0,2,5"  "0-3"  "#249872755"  "EXAM(0)|1"',
    )
    parser.add_argument(
        "--config",
        metavar="路径",
        help="指定配置文件路径 (默认 config.yml), 亦可用环境变量 CXKITTY_CONFIG",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="自动交卷, 跳过交卷前的交互确认 (等价于 exam.confirm_submit=false)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="无界面模式: 不绘制 TUI, 只输出日志 (WebUI 托管任务自动启用)",
    )
    parser.add_argument("--list-accounts", action="store_true", help="列出所有会话账号及序号后退出")
    parser.add_argument(
        "--list-courses",
        action="store_true",
        help="登录后列出所有课程及序号后退出 (建议配合 --account 使用)",
    )
    return parser.parse_args()


# 必须在 import config 之前完成参数解析并注入配置路径
args = parse_args()
if args.config:
    os.environ["CXKITTY_CONFIG"] = args.config
if args.account is not None:
    os.environ.setdefault("CXKITTY_ACCOUNT_INDEX", str(args.account))

from rich.align import Align
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text
from rich.traceback import install

import config
import dialog
from course_runner import TASK_LABELS, CourseRunner, CourseUI, TaskUnit
from cxapi import ChaoXingAPI, ChapterContainer, ClassSelector, ExamDto
from logger import Logger
from resolver import QuestionResolver
from runtime_progress import runtime_progress
from utils import __version__, account_lock, ck2dict, find_session, sessions_load

# WebUI 托管任务没有终端：不绘制 TUI，避免把整屏界面写进任务日志
HEADLESS = bool(args.headless or os.environ.get("CXKITTY_JOB_ID") or not sys.stdout.isatty())

api = ChaoXingAPI()
console = Console(height=config.TUI_MAX_HEIGHT)
logger = Logger("Main")


def scoped_export_name(prefix: str, item_id: int | str) -> str:
    """并发任务使用运行级文件名，避免不同账号导出互相覆盖。"""
    run_id = os.environ.get("CXKITTY_RUN_ID", "")
    safe_run_id = "".join(char for char in run_id if char.isalnum() or char in "_-")
    suffix = f"_{safe_run_id}" if safe_run_id else ""
    return f"{prefix}_{item_id}{suffix}.json"


install(console=console, show_locals=False)

layout = Layout()
lay_left = Layout(name="Left")
lay_right = Layout(name="Right", size=60)
lay_right_content = Layout(name="RightContent")
lay_session_notice = Layout(name="session_notice", size=6)
lay_right.update(lay_right_content)
_notice_shown = False
_notice_lock = threading.Lock()


class NullLive:
    """无界面模式下替代 rich.Live 的空实现。"""

    def __init__(self, *_args, **_kwargs) -> None: ...

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None: ...

    def start(self) -> None: ...

    def stop(self) -> None: ...


def make_live():
    if HEADLESS:
        return NullLive()
    return Live(layout, console=console, refresh_per_second=4)


def _show_notice(panel: Panel) -> None:
    global _notice_shown
    with _notice_lock:
        if not _notice_shown:
            lay_right.split_column(lay_right_content, lay_session_notice)
            _notice_shown = True
        lay_session_notice.update(panel)


def _hide_notice() -> None:
    global _notice_shown
    with _notice_lock:
        if _notice_shown:
            lay_right.unsplit()
            lay_right.update(lay_right_content)
            _notice_shown = False


def on_captcha_after(times: int):
    """识别验证码开始 回调"""
    _show_notice(Panel(f"[yellow]正在识别验证码，第 {times} 次...", title="[red]接口风控", border_style="yellow"))


def on_captcha_before(status: bool, code: str):
    """验证码识别完成 回调"""
    if status is True:
        _show_notice(
            Panel(f"[green]验证码识别成功：[yellow]{code}[green]，提交正确", title="[red]接口风控", border_style="green")
        )
        threading.Timer(5.0, _hide_notice).start()
    else:
        _show_notice(
            Panel(f"[red]验证码识别：[yellow]{code}[red]，提交错误，稍后重试", title="[red]接口风控", border_style="red")
        )


def on_face_detection_after(orig_url):
    """人脸识别开始 回调"""
    _show_notice(Panel(f"[yellow]正在准备人脸识别...\nURL:{orig_url}", title="[red]人脸识别", border_style="yellow"))


def on_face_detection_before(object_id: str, image_path: PathLike):
    """人脸识别成功 回调"""
    _show_notice(
        Panel(
            f"[green]人脸识别提交成功：\nobjectId={object_id}\npath={image_path}",
            title="[red]人脸识别",
            border_style="green",
        )
    )
    threading.Timer(5.0, _hide_notice).start()


class TaskBoard:
    """课程内并行任务看板（TUI）。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active: dict[str, TaskUnit] = {}
        self.waiting: dict[str, tuple[TaskUnit, float]] = {}
        self.done = 0
        self.failed = 0
        self.note = ""

    def __rich_console__(self, console, options):
        table = Table(expand=True, border_style="blue", show_edge=False)
        table.add_column("类型", width=4, no_wrap=True)
        table.add_column("章节 / 任务", ratio=3, overflow="ellipsis", no_wrap=True)
        table.add_column("进度", ratio=2)
        table.add_column("", width=8, justify="right", no_wrap=True)
        with self.lock:
            units = list(self.active.values())
            waiting = list(self.waiting.values())
        for unit in units:
            info = unit.progress or {}
            percent = float(info.get("percent") or 0)
            table.add_row(
                f"[cyan]{TASK_LABELS[unit.kind]}",
                Text(f"{unit.chapter_label} · {unit.title}"),
                ProgressBar(total=100, completed=percent, width=None),
                f"{percent:5.1f}%",
            )
        now = time.monotonic()
        for unit, until in waiting:
            table.add_row(
                f"[dim]{TASK_LABELS[unit.kind]}",
                Text(f"{unit.chapter_label} · {unit.title}", style="dim"),
                Text("课间等待", style="dim"),
                f"[dim]{max(0, int(until - now))}s",
            )
        if not units and not waiting:
            table.add_row("", Text(self.note or "等待任务…", style="yellow"), "", "")
        yield Panel(
            table,
            title=f"并行任务  [green]完成 {self.done}[/]  [red]失败 {self.failed}[/]",
            border_style="blue",
        )


class RichCourseUI(CourseUI):
    """命令行 TUI：左侧上方为并行任务看板，下方显示最近开始任务的详细界面；右侧为章节列表。"""

    def __init__(self, chap: ChapterContainer) -> None:
        self.chap = chap
        self.board = TaskBoard()
        self.lay_board = Layout(self.board, name="board", size=8)
        self.lay_focus = Layout(name="focus")
        self.focus_id: str | None = None
        lay_left.split_column(self.lay_board, self.lay_focus)
        self.lay_focus.update(Panel(Align.center("[yellow]正在扫描章节，请稍等...", vertical="middle")))
        self.chapters_changed(chap)

    def _resize(self) -> None:
        rows = len(self.board.active) + len(self.board.waiting)
        self.lay_board.size = max(5, min(12, rows + 4))

    def chapters_changed(self, chap: ChapterContainer) -> None:
        lay_right_content.update(Panel(chap, title=f"《{chap.name}》章节列表", border_style="blue"))

    def task_started(self, unit: TaskUnit) -> None:
        with self.board.lock:
            self.board.active[unit.id] = unit
            self.board.waiting.pop(unit.id, None)
        self._resize()
        if unit.resolver is not None:
            self.focus_id = unit.id
            self.lay_focus.update(unit.resolver)

    def task_waiting(self, unit: TaskUnit, seconds: int) -> None:
        with self.board.lock:
            self.board.active.pop(unit.id, None)
            self.board.waiting[unit.id] = (unit, time.monotonic() + seconds)
        self._resize()

    def task_finished(self, unit: TaskUnit) -> None:
        with self.board.lock:
            self.board.active.pop(unit.id, None)
            self.board.waiting.pop(unit.id, None)
            if unit.state == "failed":
                self.board.failed += 1
            elif unit.state == "done":
                self.board.done += 1
            remaining = list(self.board.active.values())
        self._resize()
        if self.focus_id == unit.id:
            focus = next((item for item in remaining if item.resolver is not None), None)
            if focus is not None:
                self.focus_id = focus.id
                self.lay_focus.update(focus.resolver)

    def message(self, text: str, style: str = "") -> None:
        self.board.note = text


def run_course_tasks(chap: ChapterContainer) -> bool:
    """章节任务点处理: 扫描并并行执行课程内全部未完成任务点
    Returns:
        bool: 课程内任务是否均正常处理
    """
    layout.split_row(lay_left, lay_right)
    ui = RichCourseUI(chap)
    runner = CourseRunner(chap, progress=runtime_progress, ui=ui, export_name=scoped_export_name)
    with make_live():
        succeeded = runner.run()
        lay_left.unsplit()
        if succeeded:
            lay_left.update(Panel(Align.center("[green]该课程已通过", vertical="middle"), border_style="green"))
        else:
            lay_left.update(
                Panel(
                    Align.center("[red]该课程存在未开放或执行失败的任务，未标记为通过", vertical="middle"),
                    border_style="red",
                )
            )
    if runner.failures:
        console.print(f"[red]《{chap.name}》共有 {len(runner.failures)} 个问题：")
        for failure in runner.failures[:20]:
            console.print(f"[red]  · {failure}")
    return succeeded


def run_exam(exam: ExamDto, export: bool = False) -> bool:
    """考试处理实现
    Args:
        exam: 考试接口对象
        export: 是否开启导出模式, 默认关闭
    """
    layout.split_row(lay_left, lay_right)
    with make_live() as live:
        # 拉取元数据
        exam.get_meta()
        # 开始考试
        exam.start()
        # 显示考试信息
        lay_right_content.update(Panel(exam, title="考试会话", border_style="blue"))

        # 若开启导出模式, 则不执行自动接管逻辑
        if export is True:
            export_path = config.EXPORT_PATH / scoped_export_name("exam", exam.exam_id)
            exam.export(export_path)
            live.stop()
            console.print(
                f"[red]请注意，导出后考试已开始计时，时间仅剩 {exam.remain_time_str}！！[/]\n"
                f"[yellow]应尽快使用 本程序 / Web端 / 客户端 作答[/]\n"
                f"[green]试卷导出路径为：{export_path}"
            )
            return True

        resolver = QuestionResolver(
            exam_dto=exam,
            fallback_save=False,  # 考试不存在临时保存特性
            fallback_fuzzer=config.EXAM["fallback_fuzzer"],
            persubmit_delay=config.EXAM["persubmit_delay"],
            progress_callback=runtime_progress.update_task,
        )
        lay_left.update(resolver)

        # 若开启交卷确认功能, 则注册提交回调
        if config.EXAM["confirm_submit"] is True:

            @resolver.reg_confirm_submit_cb
            def confirm(completed_cnt, incompleted_cnt, mistakes, exam_dto):
                if HEADLESS:
                    # 无人值守时无法交互确认：保留作答、不交卷，由用户自行确认后交卷
                    logger.warning(
                        f"答题完毕 (完成 {completed_cnt} 题)，当前为无人值守模式且开启了交卷确认，"
                        f"已保留作答但未交卷。如需自动交卷请关闭 exam.confirm_submit 或使用 -y"
                    )
                    return False
                live.stop()
                answer = Prompt.ask(
                    f"答题完毕，完成 [bold green]{completed_cnt}[/] 题，"
                    f"未完成 [bold red]{incompleted_cnt}[/] 题，"
                    f"请确认是否立即交卷",
                    console=console,
                    choices=["y", "n"],
                    default="y",
                )
                if answer != "y":
                    return False
                live.start()
                return True

        return resolver.execute()


def login_saved_session(sess) -> bool:
    """加载会话存档; 失效时在账号锁内重登 (多个课程进程只会有一个真正重登)。"""
    api.session.ck_load(ck2dict(sess.ck))
    if api.accinfo():
        return True
    console.print("[yellow]会话失效, 尝试使用存档密码重新登录")
    with account_lock(sess.puid):
        # 拿到锁后先看其他进程是否已经重登并写回了新会话
        fresh = find_session(sess.puid)
        if fresh is not None and fresh[1].ck != sess.ck:
            api.session.ck_load(ck2dict(fresh[1].ck))
            if api.accinfo():
                console.print("[green]已使用其他任务刷新后的会话")
                return True
        return bool(dialog.relogin(console, sess, api))


def select_account(acc_sessions) -> None:
    if not acc_sessions:
        if args.account is not None or args.puid:
            console.print("[red]会话存档为空, 无法使用 --account/--puid, 请先登录一次")
            sys.exit(1)
        if HEADLESS:
            console.print("[red]会话存档为空, 无人值守模式无法交互登录")
            sys.exit(1)
        console.print("[yellow]会话存档为空, 请登录账号")
        dialog.login(console, api)
        return

    if args.puid:
        found = find_session(args.puid)
        if found is None:
            console.print(f"[red]未找到 puid={args.puid} 的会话存档")
            sys.exit(1)
        index, sess = found
        os.environ["CXKITTY_ACCOUNT_INDEX"] = str(index)
    elif args.account is not None:
        if not 0 <= args.account < len(acc_sessions):
            console.print(
                f"[red]账号序号 {args.account} 超出范围 "
                f"(共 {len(acc_sessions)} 个, 有效 0~{len(acc_sessions) - 1})"
            )
            sys.exit(1)
        sess = acc_sessions[args.account]
    elif config.MULTI_SESS and not HEADLESS:
        dialog.select_session(console, acc_sessions, api)
        return
    else:
        sess = acc_sessions[0]

    if not login_saved_session(sess):
        console.print("[red]自动重登失败 (无存档密码或密码错误), 请重新登录该账号")
        sys.exit(1)


def main() -> None:
    # --yes: 全局关闭交卷确认, 便于无人值守批量运行
    if args.yes:
        config.EXAM["confirm_submit"] = False

    if not HEADLESS:
        dialog.logo(console)
    acc_sessions = sessions_load()

    if args.list_accounts:
        dialog.print_sessions(console, acc_sessions)
        sys.exit()

    select_account(acc_sessions)

    logger.info("\n-----*任务开始执行*-----")
    logger.info(f"Ver. {__version__}")
    dialog.accinfo(console, api)
    successful_tasks: list[str] = []
    failed_tasks: list[str] = []
    exit_code = 0
    runtime_progress.start(args.course or "", 0, account_name=str(getattr(api.acc, "name", "") or ""))
    try:
        # 拉取预先上传的人脸图片 (已存在则不重复下载)
        if config.FETCH_UPLOADED_FACE is True:
            face_file = config.FACE_PATH / f"{api.acc.puid}.jpg"
            if not face_file.exists():
                try:
                    if face_url := api.fetch_face():
                        api.save_face(face_url, config.FACE_PATH)
                except Exception as error:  # 人脸图片只在风控时需要，失败不阻塞任务
                    logger.warning(f"预上传人脸拉取失败 -> {error.__class__.__name__} {error}")
        classes = api.fetch_classes()

        if args.list_courses:
            dialog.print_classes(console, classes)
            runtime_progress.finish("completed", "课程列表已输出", completed=0, failed=0)
            sys.exit()

        if args.course is not None:
            command = args.course
            console.print(f"[green]命令行课程选择语句:[/] {command}")
        elif HEADLESS:
            console.print("[red]无人值守模式必须使用 -c 指定课程")
            sys.exit(2)
        else:
            command = dialog.select_class(console, classes)

        api.session.reg_captcha_after(on_captcha_after)
        api.session.reg_captcha_before(on_captcha_before)
        api.session.reg_face_after(on_face_detection_after)
        api.session.reg_face_before(on_face_detection_before)

        selector = ClassSelector(command, classes)
        batch_total = len(selector)
        runtime_progress.start(command, batch_total)
        if batch_total == 0:
            console.print(f"[red]选择语句未匹配到任何课程: {command}")
            logger.error(f"选择语句未匹配到任何课程: {command}")
            runtime_progress.finish("failed", "选择语句未匹配到任何课程", completed=0, failed=1)
            sys.exit(1)

        # 手动推进选择器，使某门课程在构造任务对象时失败后仍能继续下一门。
        task_iterator = iter(selector)
        for batch_index in range(1, batch_total + 1):
            task_name = f"批次 {batch_index}"
            runtime_progress.update_batch(
                current=batch_index,
                total=batch_total,
                completed=len(successful_tasks),
                failed=len(failed_tasks),
                message=f"正在加载{task_name}",
            )
            runtime_progress.update_course(name=task_name, index=batch_index, total=batch_total)
            try:
                task_obj = next(task_iterator)

                if isinstance(task_obj, ChapterContainer):
                    task_name = f"课程《{task_obj.name}》"
                    runtime_progress.update_course(name=task_obj.name, index=batch_index, total=batch_total)
                    if run_course_tasks(task_obj):
                        successful_tasks.append(task_name)
                    else:
                        failed_tasks.append(f"{task_name}：存在未开放或执行失败的任务")

                elif isinstance(task_obj, ExamDto):
                    task_name = f"考试 #{task_obj.exam_id}"
                    runtime_progress.update_course(name=task_name, index=batch_index, total=batch_total)
                    if run_exam(task_obj):
                        successful_tasks.append(task_name)
                    else:
                        failed_tasks.append(f"{task_name}：存在未完成、未交卷或提交失败的题目")

                elif isinstance(task_obj, list):
                    task_name = f"考试选择批次 {batch_index}"
                    # 非交互模式无法二次选择，所选任务未执行应计为失败。
                    if args.course is not None or HEADLESS:
                        raise ValueError("非交互模式下考试需指定具体序号，如 EXAM(0)|<课程>")
                    exam, export = dialog.select_exam(console, task_obj, api)
                    task_name = f"考试 #{exam.exam_id}"
                    runtime_progress.update_course(name=task_name, index=batch_index, total=batch_total)
                    if run_exam(exam, export):
                        successful_tasks.append(task_name)
                    else:
                        failed_tasks.append(f"{task_name}：存在未完成、未交卷或提交失败的题目")

                else:
                    raise TypeError(f"不支持的任务对象：{type(task_obj).__name__}")

            except KeyboardInterrupt:
                raise
            except Exception as error:
                failed_tasks.append(f"{task_name}：{error.__class__.__name__} {error}")
                console.print_exception(show_locals=False)
                console.print(f"[red]{task_name}执行失败，继续下一批任务[/]")
                logger.error(f"{task_name}执行失败，继续下一批任务", exc_info=True)
            finally:
                runtime_progress.update_batch(
                    current=batch_index,
                    total=batch_total,
                    completed=len(successful_tasks),
                    failed=len(failed_tasks),
                    message=f"{task_name}处理结束",
                )

    except Exception as err:
        exit_code = 1
        failed_tasks.append(f"任务初始化：{err.__class__.__name__} {err}")
        console.print_exception(show_locals=False)
        logger.error("\n-----*程序运行异常退出*-----", exc_info=True)
        if isinstance(err, json.JSONDecodeError):
            console.print("[red]JSON 解析失败, 可能为账号 ck 失效, 请重新登录该账号")
        else:
            console.print("[bold red]程序运行出现错误, 请截图保存并附上 log 文件在 issue 提交")
    except KeyboardInterrupt:
        exit_code = 130
        console.print("[yellow]手动中断程序运行")
    else:
        if failed_tasks:
            exit_code = 1

    if successful_tasks or failed_tasks:
        console.print(f"\n[bold]执行汇总：成功 {len(successful_tasks)}，失败 {len(failed_tasks)}[/]")
        for task_name in successful_tasks:
            console.print(f"[green]  ✓ {task_name}[/]")
        for failure in failed_tasks:
            console.print(f"[red]  ✗ {failure}[/]")

    if exit_code == 0:
        runtime_progress.finish(
            "completed", "全部任务执行完成", completed=len(successful_tasks), failed=len(failed_tasks)
        )
        logger.info("\n-----*任务执行完毕, 程序退出*-----")
        console.print("[green]任务已完成, 程序退出")
    else:
        final_state = "interrupted" if exit_code == 130 else "failed"
        runtime_progress.finish(
            final_state,
            "任务已中断" if exit_code == 130 else "任务执行失败",
            completed=len(successful_tasks),
            failed=len(failed_tasks),
        )
        logger.error(f"\n-----*任务执行结束，退出码 {exit_code}*-----")
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
