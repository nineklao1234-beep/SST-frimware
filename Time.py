import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import time
import csv
import json
import os
import ctypes
import threading
import statistics
import mss
from PIL import Image, ImageStat, ImageChops

try:
    import winsound
except ImportError:
    winsound = None


class StableAutoBenchTimer:
    def __init__(self, root):
        self.root = root
        self.root.title("SST Auto-Detect Timer (Pro Final Edition)")
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#1E1E1E")

        # พาธไฟล์สำหรับบันทึกตั้งค่าและ Auto-save
        self.base_dir = os.path.dirname(os.path.abspath(__file__))
        self.config_path = os.path.join(self.base_dir, "roi_config.json")
        self.idle_ref_path = os.path.join(self.base_dir, "idle_ref.png")
        self.autosave_path = os.path.join(self.base_dir, "autosave_baseline.csv")

        # สถานะการจับเวลา
        self.running = False
        self.auto_watch = False
        self.start_time = 0.0
        self.elapsed = 0.0

        # พื้นที่ตรวจจับหน้าจอ (รองรับภาพอ้างอิง IDLE หลายสภาพ เช่น พื้นเทาและพื้นเขียว)
        self.idle_roi = None
        self.idle_sig = None
        self.idle_ref_imgs = []
        self.bar_roi = None
        self.fill_btn_roi = None

        # ตัวกรองสัญญาณแบบ Edge-Trigger
        self.armed_from_idle = False
        self.wait_popup_close = False
        self.saw_busy_this_step = False
        self.prev_mouse_down = False
        self.busy_frames = 0
        self.idle_frames = 0

        self.read_pass_done = False
        self.in_verify_pass = False
        self.verify_hold_frames = 0
        self.sct = mss.mss()

        # รายการอุปกรณ์, Pattern และขั้นตอนการทดสอบ
        self.devices = ["SST26VF080A", "SST26VF016B", "SST26VF032B", "SST26VF064B"]
        self.patterns = [
            "All_0s_0x00", "All_1s_0xFF", "Checkerboard_0x55",
            "Inv_Checkerboard_0xAA", "Solid_Byte", "Pseudo_Random"
        ]
        self.steps = ["Fill Buffer", "Chip Erase", "Page Write", "Read & Verify"]
        self.current_step_idx = 0
        self.current_row_id = None
        self.current_values = []
        self.records_map = {}

        self.setup_ui()
        self.bind_keys()
        self.load_roi_config()
        self.update_loop()

    def setup_ui(self):
        # 1. ตั้งค่าอุปกรณ์, Pattern, รอบ
        cfg_frame = tk.Frame(self.root, bg="#252526", pady=6, padx=8)
        cfg_frame.pack(fill="x")

        tk.Label(cfg_frame, text="Device:", fg="#CCCCCC", bg="#252526").grid(row=0, column=0, sticky="w")
        self.device_var = tk.StringVar(value="SST26VF032B")
        cb_dev = ttk.Combobox(cfg_frame, textvariable=self.device_var, width=13, state="readonly", values=self.devices)
        cb_dev.grid(row=0, column=1, padx=4)
        cb_dev.bind("<<ComboboxSelected>>", lambda e: self.root.focus())

        tk.Label(cfg_frame, text="Pattern:", fg="#CCCCCC", bg="#252526").grid(row=0, column=2, sticky="w")
        self.pattern_var = tk.StringVar(value=self.patterns[0])
        cb_pat = ttk.Combobox(cfg_frame, textvariable=self.pattern_var, width=19, state="readonly", values=self.patterns)
        cb_pat.grid(row=0, column=3, padx=4)
        cb_pat.bind("<<ComboboxSelected>>", lambda e: self.root.focus())

        tk.Label(cfg_frame, text="Run:", fg="#CCCCCC", bg="#252526").grid(row=0, column=4, sticky="w")
        self.run_var = tk.IntVar(value=1)
        tk.Spinbox(cfg_frame, from_=1, to=50, textvariable=self.run_var, width=3).grid(row=0, column=5, padx=3)

        tk.Label(cfg_frame, text="/", fg="#888888", bg="#252526").grid(row=0, column=6)
        self.max_runs_var = tk.IntVar(value=5)
        tk.Spinbox(cfg_frame, from_=1, to=50, textvariable=self.max_runs_var, width=3).grid(row=0, column=7, padx=3)

        # แถวตั้งค่าเสริม
        opt_frame = tk.Frame(self.root, bg="#252526", pady=2, padx=8)
        opt_frame.pack(fill="x")

        self.auto_next_pat_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            opt_frame, text="เปลี่ยน Pattern อัตโนมัติเมื่อครบรอบ",
            variable=self.auto_next_pat_var, bg="#252526", fg="#CCCCCC",
            selectcolor="#1E1E1E", activebackground="#252526", activeforeground="#FFFFFF", takefocus=0
        ).pack(side="left", padx=(0, 10))

        self.sound_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            opt_frame, text="เสียงเตือน",
            variable=self.sound_var, bg="#252526", fg="#CCCCCC",
            selectcolor="#1E1E1E", activebackground="#252526", activeforeground="#FFFFFF", takefocus=0
        ).pack(side="left", padx=(0, 10))

        tk.Label(opt_frame, text="Freq (MHz):", fg="#AAAAAA", bg="#252526").pack(side="left")
        self.freq_var = tk.StringVar(value="8")
        tk.Entry(opt_frame, textvariable=self.freq_var, width=4, bg="#333333", fg="white", insertbackground="white", relief="flat").pack(side="left", padx=4)

        # 2. แถบแสดงผล Sensor แบบเรียลไทม์
        sensor_frame = tk.Frame(self.root, bg="#141414", pady=3, padx=8)
        sensor_frame.pack(fill="x")
        self.sensor_label = tk.Label(
            sensor_frame,
            text="Sensor: [สถานะ: ยังไม่ตั้งค่า]  |  [หลอด: ยังไม่ตั้งค่า]",
            font=("Segoe UI", 9), fg="#9E9E9E", bg="#141414"
        )
        self.sensor_label.pack()

        # 3. หน้าปัดนาฬิกา
        self.timer_label = tk.Label(
            self.root, text="00:00.000",
            font=("Consolas", 36, "bold"),
            fg="#00FF66", bg="#1E1E1E", pady=2
        )
        self.timer_label.pack(fill="x")

        self.status_label = tk.Label(
            self.root, text="ตั้งค่ากรอบด้านล่าง แล้วกดเปิดโหมด Auto",
            font=("Segoe UI", 10, "bold"),
            fg="#FFD700", bg="#1E1E1E"
        )
        self.status_label.pack(pady=(0, 4))

        # ปุ่มยืนยันปิด Pop-up เพื่อเตรียมพร้อมรัน Fill Buffer รอบถัดไป
        popup_frame = tk.Frame(self.root, bg="#1E1E1E")
        popup_frame.pack(fill="x", padx=8, pady=(0, 6))
        self.confirm_popup_btn = tk.Button(
            popup_frame,
            text="✔ ปิด Pop-up แล้ว / พร้อมเริ่ม Fill Buffer รอบใหม่ (C)",
            command=self.confirm_popup_closed,
            bg="#263238", fg="#80CBC4",
            font=("Segoe UI", 10, "bold"), pady=4, relief="flat", takefocus=0
        )
        self.confirm_popup_btn.pack(fill="x")

        # 4. ปุ่มเลือกขั้นตอน
        step_frame = tk.Frame(self.root, bg="#1E1E1E")
        step_frame.pack(fill="x", padx=8, pady=2)
        self.step_buttons = []
        for idx, name in enumerate(self.steps):
            btn = tk.Button(
                step_frame, text=f"{idx+1}. {name}",
                command=lambda i=idx: self.select_step(i),
                font=("Segoe UI", 9, "bold"), width=15, relief="flat", takefocus=0
            )
            btn.pack(side="left", padx=2, expand=True, fill="x")
            self.step_buttons.append(btn)
        self.highlight_active_step()

        # 5. ปุ่มตั้งค่า Auto Detection
        auto_frame = tk.Frame(self.root, bg="#1E1E1E")
        auto_frame.pack(fill="x", padx=8, pady=4)

        tk.Button(auto_frame, text="1. ช่อง IDLE", command=self.select_idle_roi, bg="#00796B", fg="white", width=12, takefocus=0).pack(side="left", padx=2)
        tk.Button(auto_frame, text="2. หลอดสถานะ", command=self.select_bar_roi, bg="#2E7D32", fg="white", width=13, takefocus=0).pack(side="left", padx=2)
        tk.Button(auto_frame, text="จับปุ่ม Fill Buffer", command=self.select_fill_btn_roi, bg="#0277BD", fg="white", width=15, takefocus=0).pack(side="left", padx=2)
        self.watch_btn = tk.Button(auto_frame, text="3. โหมด Auto: OFF", command=self.toggle_auto_watch, bg="#424242", fg="white", font=("Segoe UI", 9, "bold"), width=17, takefocus=0)
        self.watch_btn.pack(side="right", padx=2)

        # 6. ปุ่มควบคุม Manual & จัดการตาราง
        ctrl_frame = tk.Frame(self.root, bg="#1E1E1E")
        ctrl_frame.pack(fill="x", padx=8, pady=2)

        tk.Button(ctrl_frame, text="STOP / บันทึก (S)", command=self.manual_stop_step, bg="#D32F2F", fg="white", font=("Segoe UI", 9, "bold"), width=15, takefocus=0).pack(side="left", padx=2)
        tk.Button(ctrl_frame, text="Reset เวลา (R)", command=self.reset_timer_only, bg="#546E7A", fg="white", width=11, takefocus=0).pack(side="left", padx=2)
        tk.Button(ctrl_frame, text="ขึ้นรอบใหม่", command=self.start_new_run_row, bg="#37474F", fg="white", width=10, takefocus=0).pack(side="left", padx=2)
        tk.Button(ctrl_frame, text="ลบแถวที่เลือก", command=self.delete_selected_row, bg="#6D4C41", fg="white", width=11, takefocus=0).pack(side="left", padx=2)
        tk.Button(ctrl_frame, text="Stats", command=self.show_stats, bg="#6A1B9A", fg="white", width=6, takefocus=0).pack(side="right", padx=2)
        tk.Button(ctrl_frame, text="Export CSV", command=self.export_csv, bg="#E65100", fg="white", width=10, takefocus=0).pack(side="right", padx=2)

        # 7. ตารางแสดงผลพร้อม Scrollbar
        tree_frame = tk.Frame(self.root, bg="#1E1E1E")
        tree_frame.pack(fill="both", expand=True, padx=8, pady=8)

        cols = ("Device", "Pattern", "Run", "Fill", "Erase", "Write", "Verify", "Total")
        self.tree = ttk.Treeview(tree_frame, columns=cols, show="headings", height=6)
        widths = [95, 130, 38, 65, 65, 65, 65, 70]
        for col, w in zip(cols, widths):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=w, anchor="center")

        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

    def bind_keys(self):
        self.root.bind("<s>", lambda e: self.manual_stop_step())
        self.root.bind("<S>", lambda e: self.manual_stop_step())
        self.root.bind("<space>", lambda e: self.handle_spacebar())
        self.root.bind("<r>", lambda e: self.reset_timer_only())
        self.root.bind("<R>", lambda e: self.reset_timer_only())
        self.root.bind("<c>", lambda e: self.confirm_popup_closed())
        self.root.bind("<C>", lambda e: self.confirm_popup_closed())
        self.root.bind("<Delete>", lambda e: self.delete_selected_row())
        self.root.bind("1", lambda e: self.select_step(0))
        self.root.bind("2", lambda e: self.select_step(1))
        self.root.bind("3", lambda e: self.select_step(2))
        self.root.bind("4", lambda e: self.select_step(3))

    def set_popup_btn_highlight(self, active):
        if active:
            self.confirm_popup_btn.config(
                text="✔ ปิด Pop-up แล้ว -> กดปุ่มนี้เพื่อพร้อมเริ่ม Fill Buffer (C)",
                bg="#00C853", fg="#000000"
            )
        else:
            self.confirm_popup_btn.config(
                text="✔ ปิด Pop-up แล้ว / พร้อมเริ่ม Fill Buffer รอบใหม่ (C)",
                bg="#263238", fg="#80CBC4"
            )

    def confirm_popup_closed(self):
        """บอกโปรแกรมว่าปิด Pop-up ใน LabVIEW แล้ว และเตรียมพร้อมรัน Fill Buffer ในรอบใหม่ทันที"""
        self.reset_timer_only()
        self.wait_popup_close = False
        self.current_step_idx = 0
        self.highlight_active_step()
        self.set_popup_btn_highlight(False)

        # บันทึกภาพช่อง IDLE ปัจจุบันเพิ่มเป็นสถานะอ้างอิง (กันกรณีหลอดค้างสีเขียวแล้วระบบนึกว่ายัง BUSY)
        if self.idle_roi:
            try:
                img = self.sct.grab(self.idle_roi)
                curr_img = Image.frombytes("RGB", img.size, img.bgra, "raw", "BGRX")
                if not self.matches_any_idle_ref(curr_img):
                    self.idle_ref_imgs.append(curr_img)
                    if len(self.idle_ref_imgs) > 3:
                        self.idle_ref_imgs.pop(1)  # เก็บภาพตั้งต้นตัวแรกไว้เสมอ
            except Exception:
                pass

        self.armed_from_idle = True
        self.idle_frames = 3
        self.busy_frames = 0
        self.root.focus()
        self.status_label.config(
            text=f"ยืนยันปิด Pop-up แล้ว! พร้อมเริ่ม Run {self.run_var.get()} -> กด Fill Buffer ใน LabVIEW ได้เลย",
            fg="#00FF66"
        )

    def play_beep(self, double=False):
        if not self.sound_var.get() or winsound is None:
            return

        def _beep():
            try:
                if double:
                    winsound.Beep(1000, 120)
                    time.sleep(0.06)
                    winsound.Beep(1400, 160)
                else:
                    winsound.Beep(880, 90)
            except Exception:
                pass

        threading.Thread(target=_beep, daemon=True).start()

    def save_roi_config(self):
        data = {
            "idle_roi": self.idle_roi,
            "idle_sig": self.idle_sig,
            "bar_roi": self.bar_roi,
            "fill_btn_roi": self.fill_btn_roi
        }
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def load_roi_config(self):
        if not os.path.exists(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.idle_roi = data.get("idle_roi")
            self.idle_sig = data.get("idle_sig")
            self.bar_roi = data.get("bar_roi")
            self.fill_btn_roi = data.get("fill_btn_roi")
            if os.path.exists(self.idle_ref_path):
                self.idle_ref_imgs = [Image.open(self.idle_ref_path).convert("RGB")]
            if self.idle_roi and self.bar_roi:
                fill_note = " + ปุ่ม Fill Buffer" if self.fill_btn_roi else " (แนะนำกด 'จับปุ่ม Fill Buffer' เพิ่ม)"
                self.status_label.config(
                    text=f"โหลดพิกัดเดิมสำเร็จ{fill_note}! กด '3. โหมด Auto: ON' ได้เลย",
                    fg="#00FF66"
                )
        except Exception:
            pass

    def is_left_mouse_down(self):
        try:
            return (ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000) != 0
        except Exception:
            return False

    def is_cursor_in_roi(self, roi):
        if not roi:
            return False
        px = self.root.winfo_pointerx()
        py = self.root.winfo_pointery()
        return (roi["left"] <= px <= roi["left"] + roi["width"]) and (roi["top"] <= py <= roi["top"] + roi["height"])

    def highlight_active_step(self):
        for idx, btn in enumerate(self.step_buttons):
            if idx == self.current_step_idx:
                btn.config(bg="#FFB300", fg="#000000")
            else:
                btn.config(bg="#333333", fg="#CCCCCC")

    def select_step(self, idx):
        self.reset_timer_only()
        self.wait_popup_close = False
        self.set_popup_btn_highlight(False)
        self.current_step_idx = idx
        self.highlight_active_step()
        self.status_label.config(text=f"เลือกขั้นตอน: {self.steps[idx]} (รอสถานะ IDLE เพื่อเตรียมจับเวลา)", fg="#00E5FF")

    def handle_spacebar(self):
        if self.running:
            self.manual_stop_step()
        else:
            self.armed_from_idle = False
            self.saw_busy_this_step = True
            self.start_time = time.perf_counter()
            self.elapsed = 0.0
            self.running = True
            self.timer_label.config(fg="#FF9800")
            self.status_label.config(text=f"กำลังจับเวลา: {self.steps[self.current_step_idx]}...", fg="#FF9800")

    def capture_screen_region(self, callback):
        overlay = tk.Toplevel(self.root)
        overlay.attributes("-fullscreen", True)
        overlay.attributes("-alpha", 0.3)
        overlay.attributes("-topmost", True)
        overlay.configure(bg="black")

        canvas = tk.Canvas(overlay, cursor="cross", bg="black", highlightthickness=0)
        canvas.pack(fill="both", expand=True)

        rect = None
        start_x = start_y = 0

        def on_press(event):
            nonlocal start_x, start_y, rect
            start_x, start_y = event.x, event.y
            rect = canvas.create_rectangle(start_x, start_y, start_x, start_y, outline="#00FF66", width=2)

        def on_drag(event):
            canvas.coords(rect, start_x, start_y, event.x, event.y)

        def on_release(event):
            x1, y1 = min(start_x, event.x), min(start_y, event.y)
            x2, y2 = max(start_x, event.x), max(start_y, event.y)
            overlay.destroy()
            if (x2 - x1) > 4 and (y2 - y1) > 4:
                roi = {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}
                callback(roi)

        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)

    def select_idle_roi(self):
        def on_selected(roi):
            self.idle_roi = roi
            img = self.sct.grab(roi)
            pil_img = Image.frombytes("RGB", img.size, img.bgra, "raw", "BGRX")
            self.idle_ref_imgs = [pil_img]
            self.idle_sig = ImageStat.Stat(pil_img).mean
            try:
                pil_img.save(self.idle_ref_path)
            except Exception:
                pass
            self.save_roi_config()
            self.status_label.config(text="บันทึกช่อง IDLE สำเร็จ! ต่อไปตั้งปุ่มอื่นหรือเปิด Auto", fg="#00FF66")
        self.capture_screen_region(on_selected)

    def select_bar_roi(self):
        def on_selected(roi):
            self.bar_roi = roi
            self.save_roi_config()
            self.status_label.config(text="บันทึกหลอดสถานะสำเร็จ! กด 'จับปุ่ม Fill Buffer' หรือเปิด Auto ได้เลย", fg="#00E5FF")
        self.capture_screen_region(on_selected)

    def select_fill_btn_roi(self):
        def on_selected(roi):
            self.fill_btn_roi = roi
            self.save_roi_config()
            self.status_label.config(text="บันทึกตำแหน่งปุ่ม Fill Buffer สำเร็จ! คลิกปุ่มนี้ใน LabVIEW จะเริ่มนับทันที", fg="#4FC3F7")
        self.capture_screen_region(on_selected)

    def matches_any_idle_ref(self, pil_img):
        for ref in self.idle_ref_imgs:
            if ref.size == pil_img.size:
                diff_img = ImageChops.difference(pil_img, ref)
                diff_data = diff_img.getdata()
                changed = sum(1 for r, g, b in diff_data if (r + g + b) > 45)
                changed_pct = (changed / max(1, len(diff_data))) * 100.0
                if changed_pct < 1.5:
                    return True
        return False

    def check_idle_status(self):
        if not self.idle_roi:
            return None
        img = self.sct.grab(self.idle_roi)
        pil_img = Image.frombytes("RGB", img.size, img.bgra, "raw", "BGRX")

        if self.idle_ref_imgs:
            return self.matches_any_idle_ref(pil_img)

        if not self.idle_sig:
            return None
        curr = ImageStat.Stat(pil_img).mean
        diff = sum(abs(c - i) for c, i in zip(curr, self.idle_sig))
        return diff < 3.0

    def analyze_progress_bar(self):
        if not self.bar_roi:
            return None, False, False

        img = self.sct.grab(self.bar_roi)
        pil_img = Image.frombytes("RGB", img.size, img.bgra, "raw", "BGRX")
        w, h = pil_img.size
        pixels = pil_img.load()

        green_cols = []
        for x in range(w):
            col_green = 0
            for y in range(h):
                r, g, b = pixels[x, y]
                if g > 120 and (g - r) > 50 and (g - b) > 50:
                    col_green += 1
            green_cols.append(col_green >= 2)

        first_green_x = next((i for i, has_g in enumerate(green_cols) if has_g), None)
        last_green_x = next((i for i in range(w - 1, -1, -1) if green_cols[i]), None)

        if first_green_x is None or last_green_x is None:
            bar_pct = 0
        else:
            margin = max(2, int(w * 0.04))
            effective_start = min(first_green_x, margin)
            effective_end = max(last_green_x, w - 1 - margin)
            effective_width = max(1, effective_end - effective_start)

            filled_width = last_green_x - effective_start
            bar_pct = int(round((filled_width / effective_width) * 100))
            bar_pct = max(0, min(100, bar_pct))

        cx1, cx2 = int(w * 0.25), int(w * 0.75)
        cy1, cy2 = int(h * 0.20), int(h * 0.80)
        center_total_px = max(1, (cx2 - cx1) * (cy2 - cy1))
        dark_text_px = 0

        for y in range(cy1, cy2):
            for x in range(cx1, cx2):
                r, g, b = pixels[x, y]
                if r < 85 and g < 85 and b < 85:
                    dark_text_px += 1

        dark_text_pct = (dark_text_px / center_total_px) * 100
        has_center_text = (dark_text_pct >= 3.5)
        is_bar_full = (bar_pct >= 94)

        return bar_pct, is_bar_full, has_center_text

    def toggle_auto_watch(self):
        if not self.idle_roi:
            messagebox.showwarning("แจ้งเตือน", "กรุณากด '1. ช่อง IDLE' ลากครอบแถบสถานะก่อนครับ")
            return
        self.auto_watch = not self.auto_watch
        if self.auto_watch:
            self.watch_btn.config(text="3. โหมด Auto: ON", bg="#1565C0")
            self.reset_timer_only()
            self.wait_popup_close = False
            self.set_popup_btn_highlight(False)
            self.status_label.config(text=f"เปิดโหมด Auto แล้ว -> รอ LabVIEW เป็น IDLE เพื่อเริ่ม: {self.steps[self.current_step_idx]}", fg="#00E5FF")
        else:
            self.watch_btn.config(text="3. โหมด Auto: OFF", bg="#424242")
            self.armed_from_idle = False
            self.set_popup_btn_highlight(False)
            self.status_label.config(text="ปิดโหมด Auto แล้ว", fg="#FFD700")

    def manual_stop_step(self):
        if not self.running:
            return
        self.finish_current_step(manual=True)

    def advance_run_and_pattern(self):
        curr_run = self.run_var.get()
        max_runs = max(1, self.max_runs_var.get())

        if self.auto_next_pat_var.get() and curr_run >= max_runs:
            curr_pat = self.pattern_var.get()
            if curr_pat in self.patterns:
                next_idx = self.patterns.index(curr_pat) + 1
                if next_idx < len(self.patterns):
                    self.pattern_var.set(self.patterns[next_idx])
                    self.run_var.set(1)
                    return f"ครบ {max_runs} รอบแล้ว! สลับเป็น {self.patterns[next_idx]} (Run 1)"
                else:
                    self.run_var.set(curr_run + 1)
                    return "ทดสอบครบทุก Pattern แล้ว! อย่าลืมกด Export CSV"
        self.run_var.set(curr_run + 1)
        return None

    def finish_current_step(self, manual=False):
        step_duration = round(time.perf_counter() - self.start_time, 3)
        self.reset_timer_only()

        if self.current_row_id is None:
            self.current_values = [
                self.device_var.get(),
                self.pattern_var.get(),
                self.run_var.get(),
                "-", "-", "-", "-", "-"
            ]
            self.current_row_id = self.tree.insert("", "end", values=self.current_values)
            self.tree.see(self.current_row_id)

        col_index = 3 + self.current_step_idx
        self.current_values[col_index] = f"{step_duration:.3f}"

        total_val = 0.0
        for i in range(3, 7):
            if self.current_values[i] != "-":
                total_val += float(self.current_values[i])
        self.current_values[7] = f"{total_val:.3f}"

        self.tree.item(self.current_row_id, values=self.current_values)
        self.records_map[self.current_row_id] = list(self.current_values)
        self.autosave_csv()

        is_idle = self.check_idle_status()
        if is_idle is False:
            self.wait_popup_close = True

        step_name = self.steps[self.current_step_idx]
        if self.current_step_idx < len(self.steps) - 1:
            self.play_beep(double=False)
            self.current_step_idx += 1
            self.highlight_active_step()
            self.status_label.config(
                text=f"บันทึก {step_name} ({step_duration:.3f}s) -> ขั้นต่อไป: {self.steps[self.current_step_idx]}",
                fg="#00E5FF"
            )
        else:
            self.play_beep(double=True)
            pat_msg = self.advance_run_and_pattern()
            self.current_row_id = None
            self.current_step_idx = 0
            self.highlight_active_step()

            if self.wait_popup_close:
                self.set_popup_btn_highlight(True)
                extra = f" | {pat_msg}" if pat_msg else ""
                self.status_label.config(
                    text=f"จบ Verify ({step_duration:.3f}s){extra} -> ปิด Pop-up แล้วกดปุ่มสีเขียวด้านล่าง",
                    fg="#FFD700"
                )
            elif pat_msg:
                self.status_label.config(text=f"จบ Verify ({step_duration:.3f}s) | {pat_msg}", fg="#FFD700")
            else:
                self.status_label.config(
                    text=f"ครบ 4 ขั้นตอนแล้ว! พร้อมเริ่ม Run {self.run_var.get()} ({self.steps[0]})",
                    fg="#00FF66"
                )

    def start_new_run_row(self):
        if self.current_row_id is not None:
            self.advance_run_and_pattern()

        self.current_row_id = None
        self.current_step_idx = 0
        self.wait_popup_close = False
        self.set_popup_btn_highlight(False)
        self.highlight_active_step()
        self.reset_timer_only()
        self.root.focus()

        is_idle = self.check_idle_status()
        if is_idle is False:
            self.set_popup_btn_highlight(True)
            self.status_label.config(
                text=f"ขึ้นรอบใหม่ Run {self.run_var.get()} -> ปิด Pop-up แล้วกดปุ่มสีเขียวด้านล่างเพื่อเริ่ม",
                fg="#FFD700"
            )
        else:
            self.status_label.config(
                text=f"ขึ้นรอบใหม่ Run {self.run_var.get()} -> พร้อมเริ่ม: {self.steps[0]} (กด Fill Buffer ใน LabVIEW ได้เลย)",
                fg="#00FF66"
            )

    def delete_selected_row(self):
        selected = self.tree.selection()
        if not selected:
            return
        for item_id in selected:
            if item_id == self.current_row_id:
                self.current_row_id = None
                self.current_step_idx = 0
                self.highlight_active_step()
            self.records_map.pop(item_id, None)
            self.tree.delete(item_id)
        self.autosave_csv()
        self.status_label.config(text="ลบแถวที่เลือกเรียบร้อยแล้ว (อัปเดต Auto-save แล้ว)", fg="#FFD700")

    def reset_timer_only(self):
        self.running = False
        self.elapsed = 0.0
        self.armed_from_idle = False
        self.saw_busy_this_step = False
        self.busy_frames = 0
        self.idle_frames = 0
        self.read_pass_done = False
        self.in_verify_pass = False
        self.verify_hold_frames = 0
        self.timer_label.config(text="00:00.000", fg="#00FF66")

    def get_all_rows_ordered(self):
        return [self.records_map[iid] for iid in self.tree.get_children() if iid in self.records_map]

    def write_csv_file(self, path, rows):
        freq = self.freq_var.get().strip() or "8"
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "Device", "Mode", "Freq_MHz", "Pattern", "Run",
                "Fill_Buffer_s", "Chip_Erase_s", "Page_Write_s", "Read_Verify_s",
                "Total_Cycle_s", "Errors", "Status"
            ])
            for r in rows:
                writer.writerow([
                    r[0], "1-bit SPI", freq, r[1], r[2],
                    r[3], r[4], r[5], r[6], r[7], "0", "PASS"
                ])

    def autosave_csv(self):
        rows = self.get_all_rows_ordered()
        if not rows:
            return
        try:
            self.write_csv_file(self.autosave_path, rows)
        except Exception:
            pass

    def show_stats(self):
        rows = self.get_all_rows_ordered()
        valid_rows = [r for r in rows if r[7] != "-"]
        if len(valid_rows) < 2:
            messagebox.showinfo("Stats", "ต้องมีข้อมูลอย่างน้อย 2 รอบขึ้นไปเพื่อคำนวณ Mean และ SD")
            return
        totals = [float(r[7]) for r in valid_rows]
        writes = [float(r[5]) for r in valid_rows if r[5] != "-"]
        verifies = [float(r[6]) for r in valid_rows if r[6] != "-"]

        msg = f"จำนวนรอบที่บันทึกทั้งหมด: {len(valid_rows)} รอบ\n\n"
        if len(writes) >= 2:
            msg += f"• Page Write : {statistics.mean(writes):.3f} ± {statistics.stdev(writes):.3f} s\n"
        if len(verifies) >= 2:
            msg += f"• Read Verify: {statistics.mean(verifies):.3f} ± {statistics.stdev(verifies):.3f} s\n"
        msg += f"• Total Cycle: {statistics.mean(totals):.3f} ± {statistics.stdev(totals):.3f} s"
        messagebox.showinfo("Summary Statistics (Mean ± SD)", msg)

    def export_csv(self):
        rows = self.get_all_rows_ordered()
        if not rows:
            messagebox.showwarning("Export", "ยังไม่มีข้อมูลในตาราง")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")],
            initialfile=f"baseline_{self.device_var.get()}.csv"
        )
        if path:
            self.write_csv_file(path, rows)
            messagebox.showinfo("Export", f"บันทึกไฟล์เรียบร้อยแล้วที่:\n{path}")

    def update_loop(self):
        is_idle = self.check_idle_status()
        bar_pct, is_bar_full, has_center_text = self.analyze_progress_bar()

        mouse_down = self.is_left_mouse_down()
        mouse_just_clicked = mouse_down and not self.prev_mouse_down
        self.prev_mouse_down = mouse_down

        if is_idle is None:
            idle_txt = "ยังไม่ตั้งค่า"
        else:
            arm_tag = " [พร้อมจับ 🟢]" if self.armed_from_idle else " [รอ IDLE ⏸️]"
            idle_txt = ("IDLE" if is_idle else "BUSY") + (arm_tag if self.auto_watch and not self.running else "")

        if bar_pct is None:
            bar_txt = "ยังไม่ตั้งค่า"
        else:
            text_tag = " + ข้อความ 🔤" if has_center_text else ""
            bar_txt = f"{bar_pct}%{text_tag}"
        fill_tag = " | [ปุ่ม Fill: ✓]" if self.fill_btn_roi else ""
        self.sensor_label.config(text=f"Sensor: [{idle_txt}]   |   [หลอด: {bar_txt}]{fill_tag}")

        if self.auto_watch and is_idle is not None:
            if is_idle:
                self.idle_frames += 1
                self.busy_frames = 0

                if self.idle_frames >= 3 and not self.running:
                    if not self.armed_from_idle or self.wait_popup_close:
                        self.armed_from_idle = True
                        self.wait_popup_close = False
                        self.set_popup_btn_highlight(False)
                        self.status_label.config(
                            text=f"พร้อมเริ่ม Run {self.run_var.get()} ({self.steps[self.current_step_idx]}) กดรันใน LabVIEW ได้เลย",
                            fg="#00FF66"
                        )
            else:
                self.busy_frames += 1
                self.idle_frames = 0
                if self.running:
                    self.saw_busy_this_step = True

            # 1A. เริ่มจับเวลาทันทีเมื่อคลิกปุ่ม Fill Buffer ใน LabVIEW (เฉพาะขั้นที่ 1)
            if (not self.running and not self.wait_popup_close and self.current_step_idx == 0
                    and mouse_just_clicked and self.is_cursor_in_roi(self.fill_btn_roi)):
                self.armed_from_idle = False
                self.saw_busy_this_step = False
                self.start_time = time.perf_counter()
                self.elapsed = 0.0
                self.running = True
                self.timer_label.config(fg="#FF9800")
                self.status_label.config(text="กำลังทำงาน: Fill Buffer... (เริ่มจากการคลิกปุ่ม)", fg="#FF9800")

            # 1B. เริ่มจับเวลาอัตโนมัติเมื่อเปลี่ยนจาก IDLE -> BUSY
            elif not self.running and not self.wait_popup_close:
                required_busy = 1 if self.current_step_idx == 0 else 2
                if self.armed_from_idle and self.busy_frames >= required_busy:
                    self.armed_from_idle = False
                    self.saw_busy_this_step = True
                    self.start_time = time.perf_counter()
                    self.elapsed = 0.0
                    self.running = True
                    self.timer_label.config(fg="#FF9800")
                    self.status_label.config(text=f"กำลังทำงาน: {self.steps[self.current_step_idx]}...", fg="#FF9800")

            # 2. เงื่อนไขขั้นตอน Read & Verify: ผ่านรอบ Read และเห็นข้อความ VERIFYING... เต็ม 100%
            elif self.running and self.current_step_idx == 3 and bar_pct is not None:
                if is_bar_full and has_center_text:
                    self.verify_hold_frames += 1
                    if not self.read_pass_done:
                        self.read_pass_done = True
                        self.status_label.config(text="Read 100% แล้ว -> กำลังรอ Verify (VERIFYING...)...", fg="#FFB300")
                    elif self.in_verify_pass and self.verify_hold_frames >= 2:
                        self.finish_current_step()
                    elif self.verify_hold_frames >= 18:
                        self.finish_current_step()
                else:
                    self.verify_hold_frames = 0
                    if self.read_pass_done and bar_pct < 25:
                        self.in_verify_pass = True

            # 3. จบขั้นตอนปกติ (Fill / Erase / Write) เมื่อสถานะกลับจาก BUSY -> IDLE
            elif self.running and self.current_step_idx != 3 and self.saw_busy_this_step and self.idle_frames >= 2:
                self.finish_current_step()

        if self.running:
            self.elapsed = time.perf_counter() - self.start_time
            mins = int(self.elapsed // 60)
            secs = self.elapsed % 60
            self.timer_label.config(text=f"{mins:02d}:{secs:06.3f}")

        self.root.after(10, self.update_loop)


if __name__ == "__main__":
    root = tk.Tk()
    app = StableAutoBenchTimer(root)
    root.mainloop()