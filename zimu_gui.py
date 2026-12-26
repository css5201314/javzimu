#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
javzimu.com 番号字幕批量下载工具 —— 图形界面版

依赖 zimu.py（核心引擎）。运行：
    python zimu_gui.py
或双击 启动GUI.bat

界面功能：
  · 粘贴/导入番号列表（每行一个，支持 # 注释、逗号/空格分隔）
  · 选择输出目录、下载模式（最佳一条 / 全部版本）、格式过滤
  · 一键批量下载，实时日志与进度
  · 全程自动识别图片验证码，无需人工干预
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time

# 有些 Python 发行版没有编译 tkinter（例如各类精简/托管版）。
# 这里做成软失败：导入不到时给出明确指引，而不是丢一堆 traceback。
try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    _TK_ERROR: Exception | None = None
except ImportError as _e:  # pragma: no cover
    tk = None  # type: ignore[assignment]
    filedialog = messagebox = ttk = None  # type: ignore[assignment]
    _TK_ERROR = _e

from zimu import (DEFAULT_BASE, DEFAULT_RATE_LIMIT, DEFAULT_RATE_WINDOW,
                  REQUESTS_PER_CODE, SC_LANG_NAMES, JavzimuClient,
                  effective_rate_per_minute, human_duration, human_minutes,
                  human_size, init_console, make_subtitlecat_client,
                  parse_codes_from_lines)


_Base = tk.Tk if tk is not None else object


class App(_Base):  # type: ignore[misc,valid-type]
    def __init__(self) -> None:
        if _TK_ERROR is not None:
            raise RuntimeError("当前 Python 缺少 tkinter，无法启动图形界面")
        super().__init__()
        self.title("JAV字幕 批量下载工具")
        self.geometry("900x680")
        self.minsize(780, 560)

        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_event = threading.Event()

        self._build_ui()
        self._update_count()
        self.after(120, self._drain_log)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}

        # ---- 番号输入 ----
        top = ttk.LabelFrame(
            self, text="番号列表（每行一个，支持范围如 ROE-001至ROE-560；# 为注释）")
        top.pack(fill="both", expand=True, **pad)

        self.txt = tk.Text(top, height=9, wrap="none", undo=True,
                           font=("Consolas", 10))
        sb = ttk.Scrollbar(top, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        sb.pack(side="left", fill="y", pady=8, padx=(0, 8))
        self.txt.insert("1.0", "MIDV-001\nSONE-001\n")
        self.txt.bind("<KeyRelease>", lambda _e: self._update_count())
        self.txt.bind("<<Paste>>", lambda _e: self.after(50, self._update_count))

        btns = ttk.Frame(top)
        btns.pack(side="right", fill="y", padx=8, pady=8)
        ttk.Button(btns, text="导入文件…", command=self._import_file, width=12).pack(pady=3)
        ttk.Button(btns, text="粘贴示例", command=self._fill_sample, width=12).pack(pady=3)
        ttk.Button(btns, text="清空", command=self._clear, width=12).pack(pady=3)
        self.lbl_count = ttk.Label(btns, text="", foreground="#0a7", width=14,
                                   anchor="w")
        self.lbl_count.pack(pady=(8, 0))

        # ---- 选项 ----
        opt = ttk.LabelFrame(self, text="下载选项")
        opt.pack(fill="x", **pad)

        r1 = ttk.Frame(opt); r1.pack(fill="x", padx=8, pady=6)
        ttk.Label(r1, text="输出目录：").pack(side="left")
        self.var_out = tk.StringVar(value=os.path.abspath("downloads"))
        ttk.Entry(r1, textvariable=self.var_out).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(r1, text="浏览…", command=self._pick_dir, width=8).pack(side="left")

        r2 = ttk.Frame(opt); r2.pack(fill="x", padx=8, pady=6)
        ttk.Label(r2, text="模式：").pack(side="left")
        self.var_mode = tk.StringVar(value="best")
        ttk.Radiobutton(r2, text="每个番号取最佳一条", value="best",
                        variable=self.var_mode).pack(side="left", padx=4)
        ttk.Radiobutton(r2, text="下载全部版本", value="all",
                        variable=self.var_mode).pack(side="left", padx=4)

        ttk.Label(r2, text="   格式：").pack(side="left", padx=(16, 0))
        self.var_ext = tk.StringVar(value="全部")
        ttk.Combobox(r2, textvariable=self.var_ext, values=["全部", "srt", "ass"],
                     width=6, state="readonly").pack(side="left", padx=4)

        ttk.Label(r2, text="   额外间隔(秒)：").pack(side="left", padx=(16, 0))
        self.var_delay = tk.StringVar(value="0")
        ttk.Entry(r2, textvariable=self.var_delay, width=6).pack(side="left", padx=4)
        ttk.Label(r2, text="(0 即可，已按站点限速自动节流)",
                  foreground="#888").pack(side="left", padx=4)

        r3 = ttk.Frame(opt); r3.pack(fill="x", padx=8, pady=6)
        self.var_overwrite = tk.BooleanVar(value=False)
        ttk.Checkbutton(r3, text="覆盖已存在文件", variable=self.var_overwrite).pack(side="left")
        self.var_listonly = tk.BooleanVar(value=False)
        ttk.Checkbutton(r3, text="只列出不下载", variable=self.var_listonly).pack(side="left", padx=16)
        self.var_loose = tk.BooleanVar(value=False)
        ttk.Checkbutton(r3, text="宽松匹配(可能下到无关字幕)",
                        variable=self.var_loose).pack(side="left", padx=16)

        r5 = ttk.Frame(opt); r5.pack(fill="x", padx=8, pady=6)
        self.var_fallback = tk.BooleanVar(value=True)
        ttk.Checkbutton(r5, text="javzimu 没找到时，用 subtitlecat 兜底补中文",
                        variable=self.var_fallback).pack(side="left")
        ttk.Label(r5, text="   语言优先：").pack(side="left")
        self.var_fb_lang = tk.StringVar(value="zh-TW,zh-CN")
        ttk.Entry(r5, textvariable=self.var_fb_lang, width=14).pack(side="left", padx=4)
        ttk.Label(r5, text="(zh-TW=繁中, zh-CN=简中)", foreground="#888").pack(side="left")

        r4 = ttk.Frame(opt); r4.pack(fill="x", padx=8, pady=6)
        ttk.Label(r4, text="代理(可选)：").pack(side="left")
        self.var_proxy = tk.StringVar(value="")
        ttk.Entry(r4, textvariable=self.var_proxy, width=32).pack(side="left", padx=4)
        ttk.Label(r4, text="例如 http://127.0.0.1:7890").pack(side="left", padx=6)

        # ---- 操作按钮 ----
        act = ttk.Frame(self); act.pack(fill="x", **pad)
        self.btn_start = ttk.Button(act, text="开始下载", command=self._start, width=14)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(act, text="停止", command=self._stop, width=10,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=8)
        self.prog = ttk.Progressbar(act, mode="determinate")
        self.prog.pack(side="left", fill="x", expand=True, padx=10)
        self.lbl_status = ttk.Label(act, text="就绪", width=22, anchor="e")
        self.lbl_status.pack(side="right")

        # ---- 日志 ----
        logf = ttk.LabelFrame(self, text="运行日志")
        logf.pack(fill="both", expand=True, **pad)
        self.log = tk.Text(logf, height=12, wrap="word", state="disabled",
                           font=("Consolas", 9), background="#fbfbfb")
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=lsb.set)
        self.log.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        lsb.pack(side="left", fill="y", pady=8, padx=(0, 8))

    # -------------------------------------------------------------- helpers
    def _pick_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.var_out.get() or ".")
        if d:
            self.var_out.set(d)

    def _import_file(self) -> None:
        p = filedialog.askopenfilename(
            title="选择番号文件",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")])
        if not p:
            return
        try:
            with open(p, "r", encoding="utf-8-sig", errors="replace") as f:
                content = f.read()
        except Exception as e:
            messagebox.showerror("读取失败", str(e))
            return
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", content)
        self._update_count()

    def _clear(self) -> None:
        self.txt.delete("1.0", "end")
        self._update_count()

    def _fill_sample(self) -> None:
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0",
                        "MIDV-001\n"
                        "SONE-001\n"
                        "IPX-580\n"
                        "# 范围写法（从 ROE-001 到 ROE-560，共 560 个）\n"
                        "ROE-001至ROE-560\n")
        self._update_count()

    def _log(self, msg: str) -> None:
        self.log_queue.put(msg)

    def _drain_log(self) -> None:
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log.configure(state="normal")
                self.log.insert("end", msg + "\n")
                self.log.see("end")
                self.log.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(120, self._drain_log)

    # --------------------------------------------------------------- runner
    def _parse_codes(self) -> list[str]:
        return parse_codes_from_lines(self.txt.get("1.0", "end").splitlines())

    def _update_count(self) -> None:
        """实时显示识别出的番号数量，范围会自动展开计数。"""
        try:
            codes = self._parse_codes()
            self.lbl_count.configure(text=f"已识别 {len(codes)} 个")
        except ValueError as e:
            self.lbl_count.configure(text="范围过大")

    def _start(self) -> None:
        try:
            codes = self._parse_codes()
        except ValueError as e:
            messagebox.showerror("范围过大", str(e))
            return
        if not codes:
            messagebox.showwarning("提示", "请先输入至少一个番号。")
            return
        out = self.var_out.get().strip() or "downloads"
        try:
            delay = max(0.0, float(self.var_delay.get()))
        except ValueError:
            delay = 1.2
        ext = self.var_ext.get()
        ext_pref = None if ext == "全部" else ext

        self.stop_event.clear()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.prog.configure(maximum=len(codes), value=0)
        self.lbl_status.configure(text="运行中…")

        self.worker = threading.Thread(
            target=self._run, daemon=True,
            args=(codes, out, self.var_mode.get(), ext_pref, delay,
                  self.var_overwrite.get(), self.var_listonly.get(),
                  self.var_proxy.get().strip(), self.var_loose.get(),
                  self.var_fallback.get(), self.var_fb_lang.get().strip()),
        )
        self.worker.start()

    def _stop(self) -> None:
        self.stop_event.set()
        self._log("\n>>> 正在停止…（等待当前请求结束）")
        self.btn_stop.configure(state="disabled")

    def _run(self, codes, out, mode, ext_pref, delay, overwrite, list_only,
             proxy, loose, fallback, fb_lang) -> None:
        log = self._log
        client = JavzimuClient(base=DEFAULT_BASE, delay=delay, proxy=proxy or None,
                               log=log, stop_event=self.stop_event, loose=loose)
        log(f"共 {len(codes)} 个番号 → {os.path.abspath(out)}")
        log(f"站点限速 {DEFAULT_RATE_LIMIT} 次请求 / {DEFAULT_RATE_WINDOW:.0f} 秒"
            f"（共享额度），已自动按此节流")
        if len(codes) > 12:
            est = len(codes) * REQUESTS_PER_CODE / effective_rate_per_minute()
            log(f"范围：{codes[0]} … {codes[-1]}")
            log(f"预计耗时约 {human_minutes(est)}，可随时点「停止」"
                f"（已下载的文件不会重复下载）")

        # ---------------- 阶段 1/2：javzimu 主源 ----------------
        log("\n" + "=" * 56)
        log(f"【阶段 1/2】javzimu 主源：共 {len(codes)} 个番号")
        log("=" * 56)
        log("首次搜索将自动完成一次验证码…\n")

        ok = empty = err = 0
        missing: list[str] = []
        t0 = time.time()
        for i, code in enumerate(codes, 1):
            if self.stop_event.is_set():
                log(">>> 已停止。")
                break
            log(f"[{i}/{len(codes)}] {code}")
            res = client.process_code(code, out, mode=mode, ext_pref=ext_pref,
                                      overwrite=overwrite, list_only=list_only)
            if res.status in ("ok", "partial"):
                ok += 1
                log(f"    → {res.message}")
            elif res.status == "empty":
                empty += 1
                log("    → 未找到字幕")
            else:
                err += 1
                log(f"    → 失败：{res.message}")

            # 没落盘任何文件的番号，留到阶段 2 去 subtitlecat 补
            if not res.saved:
                missing.append(code)

            if list_only and res.subtitles:
                for s in res.subtitles[:20]:
                    log(f"       · {s.name:42} [{s.ext:3}] 时长 {human_duration(s.duration)}")

            self.after(0, lambda v=i: self.prog.configure(value=v))
            self.after(0, lambda v=i: self.lbl_status.configure(text=f"{v}/{len(codes)}"))
            if i < len(codes):
                self.stop_event.wait(delay)

        log("\n" + "-" * 56)
        log(f"阶段 1 完成：成功 {ok} · 无结果 {empty} · 失败 {err}"
            f" · 耗时 {time.time() - t0:.1f}s")

        # ---------------- 阶段 2/2：subtitlecat 兜底 ----------------
        fb_ok = fb_miss = 0
        if fallback and not list_only and missing and not self.stop_event.is_set():
            langs = [x.strip() for x in (fb_lang or "").split(",") if x.strip()]
            log("\n" + "=" * 56)
            log(f"【阶段 2/2】javzimu 已全部跑完，"
                f"{len(missing)} 个番号没拿到字幕，转 subtitlecat 兜底")
            log(f"语言优先：{'/'.join(SC_LANG_NAMES.get(x, x) for x in langs)}")
            log("=" * 56)
            sc = make_subtitlecat_client(
                proxy=proxy or None, timeout=45, retries=4, delay=1.0,
                lang_preference=langs, log=log, stop_event=self.stop_event)
            if sc is None:
                log("! 找不到 subtitlecat 模块，已跳过兜底")
            else:
                for i, code in enumerate(missing, 1):
                    if self.stop_event.is_set():
                        log(">>> 已停止。")
                        break
                    log(f"[兜底 {i}/{len(missing)}] {code}")
                    try:
                        sub = sc.fetch(code)
                    except Exception as e:
                        log(f"    ! subtitlecat 出错：{e}")
                        sub = None
                    if not sub:
                        fb_miss += 1
                        log("    → subtitlecat 也没有中文字幕")
                        continue
                    dest = os.path.join(out, f"{code}.srt")
                    if os.path.exists(dest) and not overwrite:
                        fb_ok += 1
                        log("    = 已存在，跳过")
                        continue
                    try:
                        os.makedirs(out, exist_ok=True)
                        tmp = dest + ".part"
                        with open(tmp, "wb") as f:
                            f.write(sub.content)
                        os.replace(tmp, dest)
                        fb_ok += 1
                        log(f"    √ 已保存 {code}.srt（"
                            f"{SC_LANG_NAMES.get(sub.lang, sub.lang)}，"
                            f"{human_size(len(sub.content))}）"
                            f"来源《{sub.source_title[:36]}》")
                    except Exception as e:
                        fb_miss += 1
                        log(f"    ! 保存失败：{e}")
                log(f"subtitlecat 兜底完成：补到 {fb_ok} · 仍缺 {fb_miss}")
        elif fallback and not list_only and not missing:
            log("\n所有番号都从 javzimu 拿到了字幕，无需兜底。")

        log("\n" + "=" * 56)
        log(f"javzimu：成功 {ok} · 无结果 {empty} · 失败 {err}")
        if fallback and not list_only and (fb_ok or fb_miss):
            log(f"subtitlecat 兜底：补到 {fb_ok} · 仍缺 {fb_miss}")
        log(f"总耗时 {time.time() - t0:.1f}s · 自动通过验证码 {client._captcha_count} 次")
        if not list_only:
            log(f"文件目录：{os.path.abspath(out)}")
        log("=" * 56)

        self.after(0, self._finish)

    def _finish(self) -> None:
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.lbl_status.configure(text="完成")


TK_HELP = """\
[错误] 当前 Python 没有 tkinter，无法启动图形界面。

  当前解释器：{exe}

解决办法（任选其一）：
  1) 安装官方 Python（https://www.python.org/downloads/），
     安装时保持勾选 "tcl/tk and IDLE" 组件；
  2) 改用命令行版本，功能完全一样：
     python zimu.py -f codes.txt -o downloads
"""


def main() -> int:
    init_console()
    if _TK_ERROR is not None:
        sys.stderr.write(TK_HELP.format(exe=sys.executable))
        return 1
    app = App()
    app.mainloop()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
