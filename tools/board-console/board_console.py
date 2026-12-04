"""MicroDuck Master 板端调试工具（Windows / Tk）。"""
import os
from pathlib import Path
import posixpath
from queue import Empty, Queue
import re
import shlex
import stat
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import unicodedata
import webbrowser

from board_client import (
    ALSA_DEVICE, AUDIO_LIMIT, AUDIO_RECORD, DAEMONS, DIAGNOSTICS, HERE, KEYBOARD_READY, KEYBOARD_SOURCE, POLICIES,
    SERVO_SOURCE,
    Board, board_address, servo_archive, validate_onnx,
)


def local_directory():
    if not getattr(sys, "frozen", False):
        return HERE.parents[1]
    executable = Path(sys.executable).resolve()
    return next((path for path in executable.parents
                 if (path / "build.sh").is_file() and (path / "scripts/keyboard-control.py").is_file()),
                executable.parent)


APP_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "MicroDuckBoardConsoleMaster"
LOCAL_DIR = local_directory()
DAEMON_BUILDS = LOCAL_DIR / "target/native/aarch64-unknown-linux-gnu/release"
TESTLOG_DIR = Path("target/native-testlog/aarch64-unknown-linux-gnu/release")
POLICY_SLOTS = ("walk", "roller", "stand", "sitstand", "ground_pick", "kick_left", "kick_right", "roulade")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
KEYS = "wasdqetclbijklygzvxrfmph"
ENTER_KEY = b"\n"
SERVO_INACTIVE = (
    "if systemctl is-active --quiet servo-web.service; then "
    'echo "请先停止 servo-web，它正在占用舵机总线。"; exit 1; fi; '
)
ROBOTD_HEALTH = """
for attempt in 1 2 3 4 5; do
    if report=$(/opt/robot/daemon/current/bin/robotctl health 2>&1); then
        printf '%s\n' "$report"
        exit 0
    fi
    sleep 2
done
printf '%s\n' "$report"
exit 1
"""


def control_key(keysym, char, state):
    key = keysym.lower()
    if key == "escape" or (state & 0x4 and key == "c"):
        return b"\x1b"
    if state & (0x4 | 0x8 | 0x20000):
        return None
    if key in ("return", "kp_enter"):
        return ENTER_KEY
    if key == "space" or char == " ":
        return b" "
    for letter in (key, char.lower()):
        if len(letter) == 1 and letter in KEYS:
            return letter.encode("ascii")
    return None


def diagnostic_keyboard(binary):
    depth = len(TESTLOG_DIR.parts)
    if binary.parent.parts[-depth:] == TESTLOG_DIR.parts:
        source = binary.parents[depth] / "scripts/keyboard-control.py"
        if source.is_file():
            return source
    return KEYBOARD_SOURCE


class Console:
    def __init__(self, window):
        self.window = window
        self.board = None
        self.job = None
        self.keys = None
        self.stop = None
        self.keyboard_ready = False
        self.key_count = 0
        self.close_after_task = False
        self.events = Queue()
        self.buttons = []
        self.relative = ""
        self.files = {}
        self.navigation = 0
        self.model_slots_pending = False
        APP_DATA.mkdir(parents=True, exist_ok=True)
        address_file = APP_DATA / "last-board.txt"
        self.address = tk.StringVar(value=address_file.read_text(encoding="utf-8").strip()
                                    if address_file.is_file() else "radxa.local")
        self.status = tk.StringVar(value="未连接")
        self.location = tk.StringVar(value="~")
        self.file_root = tk.StringVar(value="home")
        self.slot = tk.StringVar(value="walk")

        window.title("MicroDuck Master 板端调试工具")
        window.geometry("980x730")
        window.minsize(780, 580)
        window.protocol("WM_DELETE_WINDOW", self.close)
        ttk.Style().configure("Heading.TLabel", font=("Microsoft YaHei UI", 12, "bold"))
        ttk.Style().configure("Treeview", rowheight=24)
        body = ttk.Frame(window, padding=14)
        body.pack(fill="both", expand=True)
        connection = ttk.Frame(body)
        connection.pack(fill="x", pady=(0, 12))
        ttk.Label(connection, text="板端地址").pack(side="left", padx=(0, 8))
        self.address_box = ttk.Entry(connection, textvariable=self.address, width=32)
        self.address_box.pack(side="left", padx=(0, 8))
        self.address_box.bind("<Return>", lambda _: self.connect())
        self.connect_button = ttk.Button(connection, text="连接", command=self.connect)
        self.connect_button.pack(side="left")
        self.disconnect_button = ttk.Button(connection, text="断开", command=self.disconnect)
        self.disconnect_button.pack(side="left", padx=6)
        self.add_button(connection, "关机", lambda: self.board_power("关机", "poweroff"))
        self.add_button(connection, "重启板端", lambda: self.board_power("重启主板", "reboot"))
        ttk.Label(connection, textvariable=self.status).pack(side="right")

        panes = ttk.Panedwindow(body, orient="vertical")
        panes.pack(fill="both", expand=True)
        tabs = self.tabs = ttk.Notebook(panes)
        panes.add(tabs, weight=2)
        debug = ttk.Frame(tabs, padding=12)
        files = self.files_tab = ttk.Frame(tabs, padding=12)
        models = self.models_tab = ttk.Frame(tabs, padding=12)
        tabs.add(debug, text="板端调试")
        tabs.add(files, text="文件与 ONNX")
        tabs.add(models, text="ONNX 槽位")

        controls = ttk.LabelFrame(debug, text="控制", padding=10)
        controls.pack(fill="x", pady=(0, 10))
        self.add_button(controls, "启动键盘控制", self.keyboard)
        self.add_button(controls, "启动 servo-web", self.start_servo)
        self.add_button(controls, "停止 servo-web",
                        lambda: self.command("停止 servo-web", "systemctl stop servo-web.service", sudo=True))
        self.add_button(controls, "打开网页", lambda: webbrowser.open(f"http://{self.board.host}:8081/"))
        self.add_button(controls, "更新本机 servo-web", self.update_servo)
        self.add_button(controls, "更换 robotd / mediad", self.update_daemons)

        diagnostics = ttk.LabelFrame(debug, text="诊断日志", padding=10)
        diagnostics.pack(fill="x", pady=(0, 10))
        self.add_button(diagnostics, "安装 --testlog 诊断版", self.update_testlog)
        self.add_button(diagnostics, "启动键盘采集", lambda: self.keyboard(testlog=True))
        self.add_button(diagnostics, "保存诊断日志", self.save_testlog)

        audio = ttk.LabelFrame(debug, text="音频", padding=10)
        audio.pack(fill="x", pady=(0, 10))
        self.add_button(audio, f"循环播放测试（{AUDIO_LIMIT} 秒）", self.test_audio)
        self.add_button(audio, "录音 5 秒并回放", lambda: self.command("录音并回放", AUDIO_RECORD, timeout=30))
        ttk.Label(audio, text=ALSA_DEVICE).pack(side="left", padx=8)

        sensors = ttk.LabelFrame(debug, text="传感器", padding=10)
        sensors.pack(fill="x")
        for name, commands in DIAGNOSTICS:
            self.add_button(sensors, f"检测 {name}", lambda n=name, c=commands: self.diagnostic(n, c))

        bar = ttk.Frame(files)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Radiobutton(bar, text="家目录 ~", value="home", variable=self.file_root,
                        command=self.switch_root).pack(side="left")
        ttk.Radiobutton(bar, text="策略目录", value="policies", variable=self.file_root,
                        command=self.switch_root).pack(side="left", padx=(6, 14))
        self.add_button(bar, "上一级", self.up)
        self.add_button(bar, "刷新", self.refresh)
        ttk.Label(bar, textvariable=self.location).pack(side="left", padx=8)

        listing = ttk.Frame(files)
        listing.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(listing, columns=("type", "size"), selectmode="extended", height=5)
        self.tree.heading("#0", text="名称")
        self.tree.heading("type", text="类型")
        self.tree.heading("size", text="大小")
        self.tree.column("type", width=95, stretch=False)
        self.tree.column("size", width=110, stretch=False, anchor="e")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(listing, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", self.open_directory)
        self.tree.bind("<Button-3>", self.file_menu)

        actions = ttk.Frame(files)
        actions.pack(fill="x", pady=(8, 0))
        ttk.Label(actions, text="策略槽位").pack(side="left", padx=(0, 6))
        ttk.Combobox(actions, textvariable=self.slot, values=POLICY_SLOTS, state="readonly",
                     width=12).pack(side="left", padx=(0, 8))
        self.add_button(actions, "选择本机 ONNX 上传", self.upload_policy)
        self.add_button(actions, "使用选中的板端 ONNX", self.select_policy)
        self.add_button(actions, "重启 robotd 生效", self.restart_robotd)

        model_bar = ttk.Frame(models)
        model_bar.pack(fill="x", pady=(0, 8))
        self.add_button(model_bar, "刷新槽位", self.refresh_model_slots)
        self.model_status = tk.StringVar()
        ttk.Label(model_bar, textvariable=self.model_status, wraplength=620).pack(side="left", padx=8)
        self.model_tree = ttk.Treeview(models, columns=("configured", "loaded"),
                                       selectmode="browse", height=len(POLICY_SLOTS))
        self.model_tree.heading("#0", text="槽位")
        self.model_tree.heading("configured", text="板端配置文件名")
        self.model_tree.heading("loaded", text="robotd 当前加载文件名")
        self.model_tree.column("#0", width=130, stretch=False)
        self.model_tree.column("configured", width=240)
        self.model_tree.column("loaded", width=240)
        model_scroll = ttk.Scrollbar(models, command=self.model_tree.yview)
        model_scroll.pack(side="right", fill="y")
        self.model_tree.configure(yscrollcommand=model_scroll.set)
        self.model_tree.pack(side="left", fill="both", expand=True)
        self.show_model_slots()
        tabs.bind("<<NotebookTabChanged>>", self.tab_changed)

        output = ttk.Frame(panes, padding=(0, 10, 0, 0))
        panes.add(output, weight=1)
        row = ttk.Frame(output)
        row.pack(fill="x", pady=(0, 6))
        self.output_title = tk.StringVar(value="板端输出")
        ttk.Label(row, textvariable=self.output_title, style="Heading.TLabel").pack(side="left")
        self.stop_button = ttk.Button(row, text="停止当前测试 / 键盘控制", command=self.request_stop)
        self.stop_button.pack(side="right")
        self.enter_button = ttk.Button(row, text="起身（发送回车）", command=self.request_standup)
        self.enter_button.pack(side="right", padx=(0, 6))
        input_row = ttk.Frame(output)
        input_row.pack(fill="x", pady=(0, 6))
        ttk.Label(input_row, text="键盘输入").pack(side="left", padx=(0, 8))
        self.keyboard_input = ttk.Entry(input_row, width=16, validate="key",
                                        validatecommand=(window.register(self.keyboard_commit), "%d", "%S"))
        self.keyboard_input.pack(side="left")
        self.keyboard_input.bind("<<Paste>>", lambda _: "break")
        self.keyboard_input.bind("<<PasteSelection>>", lambda _: "break")
        self.keyboard_input.bind("<FocusOut>", self.keyboard_blur)
        self.key_receipt = tk.StringVar(value="启动键盘控制后点此输入框")
        ttk.Label(input_row, textvariable=self.key_receipt).pack(side="left", padx=8)
        self.keyboard_status = tk.StringVar()
        ttk.Label(output, textvariable=self.keyboard_status).pack(fill="x")
        self.log_view = tk.Text(output, height=12, state="disabled", wrap="word", takefocus=True,
                                font=("Microsoft YaHei UI", 10), background="#17212b",
                                foreground="#ebf1f6", insertbackground="white", relief="flat", padx=10, pady=8)
        self.log_view.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(output, command=self.log_view.yview)
        scroll.pack(side="right", fill="y")
        self.log_view.configure(yscrollcommand=scroll.set)
        key_tag = f"MicroDuckKeyboard:{window}"

        def bind_keyboard(widget):
            widget.bindtags((key_tag, *widget.bindtags()))
            for child in widget.winfo_children():
                bind_keyboard(child)

        # Intercept input before Tk can insert it or click a button with Space.
        window.bind_class(key_tag, "<KeyPress>", self.key_press)
        bind_keyboard(window)
        self.update_buttons()
        self.window.after(60, self.poll)

    def add_button(self, parent, label, callback):
        button = ttk.Button(parent, text=label, command=callback)
        button.pack(side="left", padx=(0, 6))
        self.buttons.append(button)

    def update_buttons(self):
        connected = self.board is not None and self.board.connected
        idle = not self.job
        for button in self.buttons:
            button.configure(state="normal" if connected and idle else "disabled")
        self.connect_button.configure(state="normal" if idle and not connected else "disabled")
        self.disconnect_button.configure(state="normal" if idle and connected else "disabled")
        self.address_box.configure(state="normal" if idle and not connected else "disabled")
        self.stop_button.configure(state="normal" if self.stop and not self.stop.is_set() else "disabled")
        keyboard = "normal" if connected and self.keyboard_accepts_input() else "disabled"
        self.enter_button.configure(state=keyboard)
        self.keyboard_input.configure(state=keyboard)
        self.status.set(self.job if self.job else f"已连接 radxa@{self.board.host}" if connected else "未连接")

    def emit(self, callback, *args):
        self.events.put((callback, args))

    def poll(self):
        try:
            for _ in range(120):
                callback, args = self.events.get_nowait()
                callback(*args)
        except Empty:
            pass
        if self.board and not self.job and not self.board.connected:
            self.append("SSH 连接已断开。\n")
            self.disconnect()
        self.window.after(60, self.poll)

    def append(self, text):
        text = ANSI.sub("", text.replace("\r\n", "\n")).replace("\r", "\n").replace("\x07", "")
        if self.keyboard_ready:
            lines = []
            for line in text.splitlines(keepends=True):
                if line.startswith(KEYBOARD_READY):
                    self.keyboard_status.set(f"板端 {line.rstrip()}")
                else:
                    lines.append(line)
            text = "".join(lines)
            if not text.strip():
                return
        if not text:
            return
        self.log_view.configure(state="normal")
        self.log_view.insert("end", text)
        if int(self.log_view.index("end-1c").split(".")[0]) > 1800:
            self.log_view.delete("1.0", "301.0")
        self.log_view.configure(state="disabled")
        self.log_view.see("end")

    def task(self, label, action, done=None, *, connecting=False, on_error=None):
        if self.job or (not connecting and not (self.board and self.board.connected)):
            return
        self.job = label
        self.update_buttons()
        self.append(f"\n── {label} ──\n")

        def worker():
            log = lambda text: self.emit(self.append, text)
            try:
                result = action(self.board, log)
            except Exception as error:
                self.emit(self.finish, label, str(error) or type(error).__name__, on_error, None)
            else:
                self.emit(self.finish, label, None, done, result)

        threading.Thread(target=worker, daemon=True).start()

    def finish(self, label, error, done, result):
        self.job = self.stop = self.keys = None
        self.keyboard_ready = False
        self.key_receipt.set("启动键盘控制后点此输入框")
        self.keyboard_status.set("")
        self.output_title.set("板端输出")
        self.stop_button.configure(text="停止当前测试 / 键盘控制")
        self.append(f"\n{label}{'失败 · ' + error if error else '完成'}\n")
        self.update_buttons()
        if self.close_after_task:
            self.close()
        else:
            if done:
                done(result)
            if self.model_slots_pending:
                self.model_slots_pending = False
                if self.tabs.select() == str(self.models_tab):
                    self.refresh_model_slots()

    def approve_host(self, hostname, fingerprint):
        answer = Queue(maxsize=1)
        self.emit(lambda: answer.put(messagebox.askyesno(
            "首次连接主板", f"信任 {hostname} 的 SSH 主机密钥？\n\n{fingerprint}", parent=self.window)))
        return answer.get()

    def connect(self):
        if self.job or (self.board and self.board.connected):
            return
        try:
            host = board_address(self.address.get())
        except ValueError as error:
            messagebox.showerror("主板地址", str(error), parent=self.window)
            return

        def action(_, log):
            board = Board(host, APP_DATA / "known_hosts", self.approve_host)
            board.connect()
            return board

        def connected(board):
            self.board = board
            self.address.set(host)
            try:
                (APP_DATA / "last-board.txt").write_text(host + "\n", encoding="utf-8")
            except OSError as error:
                self.append(f"保存地址失败 · {error}\n")
            self.update_buttons()
            if self.tabs.select() == str(self.models_tab):
                self.refresh_model_slots()
            else:
                self.refresh()

        self.task(f"连接 radxa@{host}", action, connected, connecting=True)

    def disconnect(self):
        if self.board:
            self.board.close()
        self.board = None
        self.relative = ""
        self.show_files((self.navigation, []))
        self.show_model_slots()
        self.update_buttons()

    def tab_changed(self, _):
        tab = self.tabs.select()
        if tab == str(self.files_tab):
            self.refresh()
        elif tab == str(self.models_tab):
            self.refresh_model_slots()

    def refresh_model_slots(self):
        if not (self.board and self.board.connected):
            return
        if self.job:
            self.model_slots_pending = True
            return
        self.model_status.set("正在读取板端 ONNX 槽位…")
        self.task("读取 ONNX 槽位", lambda board, _: board.model_slots(), self.show_model_slots,
                  on_error=lambda _: self.show_model_slots(status="读取失败，见板端输出。"))

    def show_model_slots(self, result=None, *, status="连接主板后显示 ONNX 槽位。"):
        self.model_tree.delete(*self.model_tree.get_children())
        slots = result["slots"] if result else {}
        for name in POLICY_SLOTS:
            entry = slots.get(name, {})
            configured = entry.get("configured") or ("已关闭" if entry.get("source") == "disabled" else "—")
            loaded = entry.get("loaded") or {
                "inactive": "当前模式未启用",
                "not_loaded": "未加载",
                "unknown": "未确认",
            }.get(entry.get("state"), "—")
            self.model_tree.insert("", "end", text=name, values=(configured, loaded))
        if result:
            modes = {"walk": "步行", "roller": "轮滑"}
            mode = modes.get(result["mode"], "未确认")
            if result["switching"]:
                mode += "（切换中）"
            configured_mode = modes.get(result["configured_mode"], "未确认")
            status = f"运行模式 {mode} · 配置模式 {configured_mode}"
            if result["live_error"]:
                status += f" · {result['live_error']}"
        self.model_status.set(status)

    def command(self, label, command, *, sudo=False, timeout=60):
        self.task(label, lambda board, log: board.run(command, sudo=sudo, log=log, timeout=timeout))

    def board_power(self, label, command):
        if messagebox.askyesno(f"确认{label}", f"{label}会断开 SSH 连接。确定继续？", parent=self.window):
            self.task(f"发送{label}请求", lambda board, log: board.run(command, sudo=True, log=log, timeout=15),
                      lambda _: self.disconnect())

    def diagnostic(self, name, commands):
        def action(board, log):
            for command in commands:
                log(f"$ {command}\n")
                board.run(command, sudo=True, log=log, timeout=15)

        self.task(f"检测 {name}", action)

    def start_servo(self):
        def action(board, log):
            board.run("systemctl restart servo-web.service", sudo=True, log=log)
            board.run("systemctl is-active servo-web.service", log=log)

        self.task("启动 servo-web", action)

    def restart_robotd(self):
        if not messagebox.askyesno("重启 robotd", "先扶稳机器人并停止运动，然后确认重启 robotd。",
                                  parent=self.window):
            return

        def action(board, log):
            board.run(SERVO_INACTIVE + "true", log=log)
            board.run("systemctl restart robotd.service", sudo=True, log=log)
            board.run("systemctl is-active robotd.service", log=log)
            log("服务已重启，正在检查 robotd 健康状态。\n")
            board.run(shlex.join(["sh", "-c", ROBOTD_HEALTH]), sudo=True, log=log)

        self.task("重启 robotd", action)

    def keyboard(self, *, testlog=False):
        if self.job or not (self.board and self.board.connected):
            return
        keys = self.keys = Queue()
        stop = self.stop = threading.Event()
        self.stop_button.configure(text="退出键盘控制")
        self.task("键盘采集" if testlog else "键盘控制", lambda board, log: board.start_keyboard(
            log, keys, stop, lambda: self.emit(self.focus_keyboard), testlog=testlog))

    def test_audio(self):
        if self.job or not (self.board and self.board.connected):
            return
        stop = self.stop = threading.Event()
        self.stop_button.configure(text="停止播放")
        self.task("循环播放测试", lambda board, log: board.test_audio(log, stop))

    def focus_keyboard(self):
        if self.stop and not self.stop.is_set():
            self.keyboard_ready = True
            self.key_count = 0
            self.key_receipt.set("等待本机按键")
            self.output_title.set("键盘控制")
            self.update_buttons()
            self.keyboard_input.focus_set()
            self.append("在「键盘输入」框按键。Enter 起身，W/A/S/D/Q/E 控制，空格归零，Esc 退出。\n")

    def keyboard_accepts_input(self):
        return self.keyboard_ready and self.stop is not None and not self.stop.is_set()

    def request_standup(self):
        if self.keyboard_accepts_input():
            self.keyboard_input.focus_set()
            # Let a focus change clear pending motion keys before queuing Enter.
            self.window.after_idle(self.send_enter, self.keys)

    def send_enter(self, keys):
        if keys is self.keys and self.keyboard_accepts_input():
            self.queue_key(ENTER_KEY)
            self.append("已提交回车，等待板端响应。\n")

    def key_press(self, event):
        if not self.keyboard_accepts_input():
            return None
        key = control_key(event.keysym, event.char, event.state)
        if key is None:
            return None
        if key == ENTER_KEY and event.widget is self.enter_button:
            self.request_standup()
            return "break"
        if key not in (b" ", b"\x1b") and (event.widget is not self.keyboard_input
                                            or self.window.focus_get() is not self.keyboard_input):
            return None
        self.queue_key(key)
        return "break"

    def keyboard_commit(self, action, text):
        if (action == "1" and len(text) == 1 and self.keyboard_accepts_input()
                and self.window.focus_get() is self.keyboard_input):
            key = control_key("", unicodedata.normalize("NFKC", text), 0)
            if key is not None:
                self.queue_key(key)
        return False

    def queue_key(self, key):
        self.key_count += 1
        label = {ENTER_KEY: "Enter", b" ": "空格", b"\x1b": "Esc"}.get(key, key.decode("ascii").upper())
        self.key_receipt.set(f"本机收到 {label} · {self.key_count} 次")
        if key == b"\x1b":
            self.request_stop()
        else:
            self.keys.put(key)

    def keyboard_blur(self, _):
        if self.keyboard_ready and not self.stop.is_set():
            try:
                while True:
                    self.keys.get_nowait()
            except Empty:
                self.keys.put(b" ")

    def request_stop(self):
        if self.stop and not self.stop.is_set():
            self.stop.set()
            self.append("正在退出键盘控制。\n" if self.keys is not None else "正在停止播放。\n")
            self.update_buttons()

    def switch_root(self):
        self.navigation += 1
        self.relative = ""
        self.show_files((self.navigation, []))
        self.refresh()

    def up(self):
        if self.relative:
            self.relative = posixpath.dirname(self.relative)
            self.show_files((self.navigation, []))
            self.refresh()

    def refresh(self):
        if self.job or not (self.board and self.board.connected):
            return
        self.navigation += 1
        token, relative = self.navigation, self.relative
        root = self.board.home if self.file_root.get() == "home" else POLICIES
        self.task("读取板端目录", lambda board, log: (token, board.list_files(root, relative)), self.show_files)

    def show_files(self, result):
        token, files = result
        if token != self.navigation:
            self.refresh()
            return
        root = "~" if self.file_root.get() == "home" else POLICIES
        self.location.set(posixpath.join(root, self.relative) if self.relative else root)
        self.tree.delete(*self.tree.get_children())
        self.files.clear()
        for item in files:
            kind = "目录" if stat.S_ISDIR(item.st_mode) else "链接" if stat.S_ISLNK(item.st_mode) else "文件"
            entry = self.tree.insert("", "end", text=item.filename,
                                     values=(kind, f"{item.st_size:,} B" if kind == "文件" else ""))
            self.files[entry] = item

    def open_directory(self, event):
        item = self.files.get(self.tree.identify_row(event.y))
        if not self.job and item and stat.S_ISDIR(item.st_mode):
            self.relative = posixpath.join(self.relative, item.filename)
            self.show_files((self.navigation, []))
            self.refresh()

    def file_menu(self, event):
        row = self.tree.identify_row(event.y)
        if self.job or not self.board or row not in self.files:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        menu = tk.Menu(self.window, tearoff=False)
        menu.add_command(label=f"删除选中的 {len(self.tree.selection())} 项", command=self.delete_files)
        menu.tk_popup(event.x_root, event.y_root)

    def selected(self):
        return [self.files[row] for row in self.tree.selection() if row in self.files]

    def delete_files(self):
        items = self.selected()
        if not items or self.job or not (self.board and self.board.connected):
            return
        targets = [(posixpath.join(self.relative, item.filename), stat.S_ISDIR(item.st_mode)) for item in items]
        is_policy = self.file_root.get() == "policies"
        root = POLICIES if is_policy else self.board.home
        paths = "\n".join(repr(posixpath.join(root, relative)) for relative, _ in targets[:10])
        if len(targets) > 10:
            paths += f"\n另有 {len(targets) - 10} 项。"
        suffix = "\n\n选中的目录及其内容都会被删除。" if any(is_dir for _, is_dir in targets) else ""
        if not messagebox.askyesno("删除板端项目", f"永久删除选中的 {len(targets)} 项？\n\n{paths}{suffix}",
                                  parent=self.window):
            return

        def action(board, log):
            if is_policy:
                board.helper("remote_policy.py", "delete", "--", *(relative for relative, _ in targets), log=log)
                return
            deleted = 0
            for relative, is_dir in targets:
                if not board.connected:
                    log("SSH 已断开，停止处理其余项目。\n")
                    break
                path = posixpath.join(root, relative)
                log(f"正在删除 {path!r}\n")
                try:
                    board.delete_home(relative, is_dir, log)
                except Exception as error:
                    log(f"未能确认删除 {path!r} · {error}\n")
                else:
                    deleted += 1
            if deleted != len(targets):
                raise RuntimeError(f"已删除 {deleted}/{len(targets)} 项，请查看逐项结果。")
            log(f"已删除 {deleted} 项。\n")

        refresh = lambda _: self.refresh()
        self.task("删除板端项目", action, refresh, on_error=refresh)

    def upload_policy(self):
        filename = filedialog.askopenfilename(title="选择本机 ONNX", filetypes=[("ONNX 模型", "*.onnx")],
                                              parent=self.window)
        if not filename:
            return
        path, slot = Path(filename), self.slot.get()
        if path.suffix.lower() != ".onnx":
            messagebox.showerror("ONNX 模型", "请选择扩展名为 .onnx 的模型。", parent=self.window)
            return
        if not messagebox.askyesno("上传并设置 ONNX", f"上传 {path.name} 并设置为 {slot} 策略？\n板端同名文件会先备份再替换。",
                                  parent=self.window):
            return

        def action(board, log):
            data = path.read_bytes()
            sha = validate_onnx(data)
            log("ONNX 校验通过，正在上传。\n")
            with board.sftp() as sftp, board.stage(sftp, "model.onnx") as stage:
                with sftp.open(stage, "wb") as destination:
                    destination.write(data)
                board.helper("remote_policy.py", "activate", "--", stage, path.name, slot, sha, log=log)

        self.task(f"上传 ONNX 到 {slot}", action, lambda _: self.refresh())

    def select_policy(self):
        items = self.selected()
        item = items[0] if len(items) == 1 else None
        if (self.file_root.get() != "policies" or self.relative or item is None
                or not stat.S_ISREG(item.st_mode) or not item.filename.lower().endswith(".onnx")):
            messagebox.showinfo("选择 ONNX", "请在策略目录顶层只选中一个 ONNX 文件。", parent=self.window)
            return
        name, slot = item.filename, self.slot.get()

        def action(board, log):
            with board.sftp() as sftp, sftp.open(posixpath.join(POLICIES, name), "rb") as source:
                sha = validate_onnx(source.read())
            board.helper("remote_policy.py", "select", "--", name, slot, sha, log=log)

        self.task(f"设置 {slot} · {name}", action)

    def update_daemons(self):
        filenames = filedialog.askopenfilenames(
            title="选择预编译的 robotd、mediad 或同时选择两项",
            filetypes=[("板端程序", DAEMONS), ("所有文件", "*")],
            initialdir=DAEMON_BUILDS if DAEMON_BUILDS.is_dir() else LOCAL_DIR,
            parent=self.window,
        )
        if not filenames:
            return
        files = {Path(filename).name: Path(filename) for filename in filenames}
        if len(files) != len(filenames) or not files.keys() <= set(DAEMONS):
            messagebox.showerror("选择板端程序", "请选择名为 robotd 或 mediad 的板端程序。",
                                 parent=self.window)
            return
        names = "、".join(files)
        paths = "\n".join(str(path) for path in files.values())
        if not messagebox.askyesno("更换板端程序", f"更换 {names}？\n\n{paths}\n\n"
                                   "正在运行的相关服务会重启。请先停止运动并托稳机器人。",
                                   parent=self.window):
            return
        self.task(f"更换 {names}", lambda board, log: board.replace_daemons(files, log))

    def update_testlog(self):
        build = LOCAL_DIR / TESTLOG_DIR
        filename = filedialog.askopenfilename(
            title="选择 --testlog 构建的 Master robotd",
            filetypes=[("板端程序", "robotd"), ("所有文件", "*")],
            initialdir=build if build.is_dir() else LOCAL_DIR,
            parent=self.window,
        )
        if not filename:
            return
        robotd = Path(filename)
        keyboard = diagnostic_keyboard(robotd)
        if robotd.name != "robotd" or not keyboard.is_file():
            messagebox.showerror("诊断版程序", "请选择 --testlog 构建的 robotd，并确认配套键盘脚本可用。",
                                 parent=self.window)
            return
        if not messagebox.askyesno(
            "安装 Master 诊断版", f"上传并替换以下文件？\n\n{robotd}\n{keyboard}\n\n"
            "请先退出旧键盘控制并停止运动。安装后从「启动键盘采集」进入，再手动按 Enter 生效。",
            parent=self.window,
        ):
            return
        self.task("安装 --testlog 诊断版",
                  lambda board, log: board.replace_daemons({"robotd": robotd}, log, keyboard=keyboard))

    def save_testlog(self):
        directory = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else HERE

        def action(board, log):
            path = board.download_testlog(directory)
            log(f"诊断日志已保存至 {path}\n")

        self.task("保存诊断日志", action)

    def update_servo(self):
        directory = filedialog.askdirectory(title="选择本机 tools/servo-web 目录", initialdir=SERVO_SOURCE,
                                            parent=self.window)
        if not directory:
            return
        source = Path(directory)

        def action(board, log):
            with tempfile.TemporaryDirectory(prefix="microduck-servo-web-") as temp:
                archive = Path(temp) / "servo-web-board.tar.gz"
                sha = servo_archive(source, archive)
                log("servo-web 打包完成，正在上传。\n")
                with board.sftp() as sftp, board.stage(sftp, archive.name) as stage:
                    sftp.put(str(archive), stage)
                    board.helper("remote_servo_web.py", stage, sha, log=log, timeout=180)

        self.task("更新 servo-web", action)

    def close(self):
        if self.job:
            if self.stop:
                self.close_after_task = True
                self.request_stop()
            else:
                self.append("请等待当前操作结束后关闭窗口。\n")
            return
        if self.board:
            self.board.close()
        self.window.destroy()


def main():
    if sys.argv[1:] == ["--self-test"]:
        import onnxruntime

        for name in ("remote_audio.py", "remote_policy.py", "remote_servo_web.py"):
            compile((HERE / name).read_text(encoding="utf-8"), name, "exec")
        compile(KEYBOARD_SOURCE.read_bytes(), str(KEYBOARD_SOURCE), "exec")
        with tempfile.TemporaryDirectory() as temp:
            servo_archive(SERVO_SOURCE, Path(temp) / "servo-web-board.tar.gz")
        window = tk.Tk()
        window.withdraw()
        Console(window)
        window.update_idletasks()
        window.destroy()
        return
    window = tk.Tk()
    Console(window)
    window.mainloop()


if __name__ == "__main__":
    main()
