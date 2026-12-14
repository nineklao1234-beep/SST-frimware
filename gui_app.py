import time
import csv
import bisect
import os
import hashlib
import zlib
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext, filedialog
import serial
import serial.tools.list_ports

# รองรับ SST26VF (ใช้ Global Unlock 0x98 / 080A ใช้ WRSR) และ SST25PF040C (ใช้ WRSR, ไม่มี Config Register)
# ตรวจรหัส capacity กับ datasheet อีกครั้ง (BF 26 40 ยึดตามที่ firmware ระบุ)
# *** BF 25 8D ของ SST25PF040C ให้ยืนยันกับค่าที่อ่านได้จากชิปจริง/datasheet ***
#     (SST25VF040B ใช้ ID เดียวกัน แต่ไม่รองรับ Page Program 256B — ห้ามใช้กับเครื่องมือนี้)
JEDEC_DB = {
    "BF 26 12": "Microchip SST26VF020A (256KB / 2Mbit)",
    "BF 26 14": "Microchip SST26VF040A (512KB / 4Mbit)",
    "BF 26 18": "Microchip SST26VF080A (1MB / 8Mbit)",
    "BF 26 40": "Microchip SST26VF 8Mbit (1MB, cap 0x40)",
    "BF 26 41": "Microchip SST26VF016 (2MB / 16Mbit)",
    "BF 26 42": "Microchip SST26VF032 (4MB / 32Mbit)",
    "BF 26 43": "Microchip SST26VF064 (8MB / 64Mbit)",
    "BF 25 4B": "Microchip SST25VF064C (8MB / 64Mbit)",
    "BF 26 6E": "Microchip SST25PF040C (512KB / 4Mbit)",
}
CHIP_BY_CAP = {0x12: 0x40000, 0x14: 0x80000, 0x18: 0x100000, 0x40: 0x100000,
               0x41: 0x200000, 0x42: 0x400000, 0x43: 0x800000, 0x4B: 0x800000,
               0x6E: 0x80000}
MAX_SPI_MHZ_BY_ID = {"BF 26 6E": 20, "BF 25 6E": 20, "BF 25 4B": 20}         # 0x8D -> 0x13
MAX_SPI_MHZ_BY_ID = {"62 06 13": 20}
DEFAULT_CHIP_SIZE = 0x200000
SWEEP_CUSTOM_HEX = "A5"   # ต้องตรงกับ custom_vals[4] ใน firmware (runAllPatternSweep)

BAUD_RATE = 921600      # ต้องตรงกับ BAUD_RATE ใน firmware (ถ้าจะใช้ 2000000 ให้แก้ทั้งสองฝั่ง)
IO_WINDOW = 2          # จำนวน WRITE_BIN ที่ส่งค้างได้พร้อมกัน (RX buffer firmware 16384 -> ไม่เกิน 3)
CRC_BLOCK = 65536       # ขนาดบล็อกที่ให้ชิปคำนวณ CRC32 ตอน Verify/Compare (ตรงกัน = ไม่ต้องอ่านข้อมูลกลับ)
IO_READ_CHUNK = 4096     # ขนาดต่อคำสั่ง READ ตอน Export/Compare/Verify (เท่ากับที่ Hex Viewer ใช้อยู่)
IO_WRITE_CHUNK = 4096    # ขนาดต่อคำสั่ง WRITE_DATA ตอน Program (firmware รับได้สูงสุด 4096)

# ---- Flash Bitmap: ค่าเลย์เอาต์ของแต่ละโหมด (แก้ที่นี่ที่เดียว) ----
BITMAP_MODE_SECTOR = "Sector"
BITMAP_MODE_PAGE = "Page"
BITMAP_LAYOUTS = {
    BITMAP_MODE_SECTOR: dict(unit=4096, cols=32, box_w=28, box_h=24, pad_x=3, pad_y=4,
                             start_x=10, start_y=10, show_text=True),
    BITMAP_MODE_PAGE:   dict(unit=256,  cols=64, box_w=10, box_h=10, pad_x=1, pad_y=1,
                             start_x=8,  start_y=8,  show_text=False),
}


# =========================================================================
# INTEL HEX  (parse / write)
# =========================================================================
def parse_intel_hex(text):
    """ แปลงข้อความ Intel HEX -> list ของ (address, bytearray) เรียงตาม address และรวม segment ที่ติดกันแล้ว
        รองรับ record: 00 data, 01 EOF, 02 ext segment addr, 04 ext linear addr, 03/05 (start addr) ข้ามไป
        raise ValueError ถ้าไฟล์ผิดรูปแบบ / checksum ไม่ตรง / ไม่มี EOF / ข้อมูลซ้อนทับกัน """
    segs = []
    cur_start = None
    cur = None
    upper = 0
    eof = False

    def flush():
        if cur is not None and len(cur) > 0:
            segs.append((cur_start, cur))

    for ln, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line[0] != ":":
            raise ValueError(f"line {ln}: ไม่ขึ้นต้นด้วย ':' (ไม่ใช่ไฟล์ Intel HEX?)")
        try:
            b = bytes.fromhex(line[1:])
        except ValueError:
            raise ValueError(f"line {ln}: มีตัวอักษรที่ไม่ใช่ hex")
        if len(b) < 5 or len(b) != b[0] + 5:
            raise ValueError(f"line {ln}: ความยาว record ไม่ถูกต้อง")
        if sum(b) & 0xFF:
            raise ValueError(f"line {ln}: checksum ไม่ตรง")

        n = b[0]
        off = (b[1] << 8) | b[2]
        t = b[3]
        d = b[4:4 + n]

        if t == 0:
            if n == 0:
                continue
            a = upper + off
            if cur is not None and a == cur_start + len(cur):
                cur.extend(d)
            else:
                flush()
                cur_start = a
                cur = bytearray(d)
        elif t == 1:
            eof = True
            break
        elif t == 2:
            if n != 2:
                raise ValueError(f"line {ln}: extended segment record ต้องมี 2 byte")
            upper = ((d[0] << 8) | d[1]) << 4
        elif t == 4:
            if n != 2:
                raise ValueError(f"line {ln}: extended linear record ต้องมี 2 byte")
            upper = ((d[0] << 8) | d[1]) << 16
        elif t in (3, 5):
            pass  # start address (ไม่เกี่ยวกับ flash)
        else:
            raise ValueError(f"line {ln}: record type 0x{t:02X} ไม่รองรับ")
    flush()

    if not eof:
        raise ValueError("ไม่พบ EOF record (:00000001FF) — ไฟล์อาจถูกตัดไม่ครบ")

    segs.sort(key=lambda s: s[0])
    merged = []
    for a, d in segs:
        if merged:
            pa, pd = merged[-1]
            end = pa + len(pd)
            if a < end:
                raise ValueError(f"ข้อมูลซ้อนทับกันที่ 0x{a:06X}")
            if a == end:
                pd.extend(d)
                continue
        merged.append((a, bytearray(d)))
    return merged


def _ihex_record(rtype, addr16, data):
    body = bytes([len(data), (addr16 >> 8) & 0xFF, addr16 & 0xFF, rtype]) + bytes(data)
    cs = (-sum(body)) & 0xFF
    return ":" + (body + bytes([cs])).hex().upper()


class IntelHexWriter:
    """ เขียน Intel HEX แบบ streaming (record ละ 16 byte, ไม่ข้ามขอบ 64KB, ใส่ ext linear addr ให้เอง) """

    def __init__(self, fobj, skip_ff=False):
        self.f = fobj
        self.skip_ff = skip_ff
        self.upper = None

    def write(self, addr, data):
        pos = 0
        n = len(data)
        while pos < n:
            a = addr + pos
            ln = min(16 - (a & 15), n - pos)
            rec = bytes(data[pos:pos + ln])
            pos += ln
            if self.skip_ff and rec.count(0xFF) == len(rec):
                continue
            up = a >> 16
            if up != self.upper:
                self.f.write(_ihex_record(4, 0, bytes([(up >> 8) & 0xFF, up & 0xFF])) + "\n")
                self.upper = up
            self.f.write(_ihex_record(0, a & 0xFFFF, rec) + "\n")

    def finish(self):
        self.f.write(":00000001FF\n")


class FlashProgrammerGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("SST25 / SST26 Tester & Failure Analysis (FA) Programmer - ESP32")
        self.root.geometry("1100x800")
        self.root.resizable(False, False)

        self.ser = None
        self.stop_requested = False
        self.jedec_read_valid = False  # Track JEDEC ID requirement
        self.is_unlocked = False       # Track Protection status
        self.ui_ready = False          # กัน event ตอนสร้าง UI ยังไม่เสร็จ
        self.busy = False              # กันสั่งงานซ้อนระหว่างที่คำสั่งกำลังรัน
        self.closing = False
        self.job_running = False       # งาน Import/Export ที่ Python คุมเอง (หลายคำสั่งต่อเนื่อง)
        self.fw_caps = set()           # ความสามารถของ firmware (จากคำสั่ง VERSION)
        self.fw_version = "?"
        self.fa_unsaved = False        # มีผล FA ที่ยังไม่ได้ export หรือไม่
        self.max_spi_mhz = None        # เพดานความเร็ว SPI ของชิปที่ตรวจพบ (None = ไม่จำกัด)

        # ขนาดชิปปัจจุบัน (ปรับตาม JEDEC ID ตอน Read ID)
        self.chip_size = DEFAULT_CHIP_SIZE

        # Global Central Active Target
        self.target_hex_addr = 0x000000
        self.target_len = 4096
        self.bytes_per_hex_view = 256

        # Multi-page Failure Analysis Data Store
        self.failed_pages = []            # Unique page start addresses (เรียงตามลำดับที่พบ)
        self.failed_page_err_counts = {}  # Page Addr -> Error Count (ใช้เป็น set lookup O(1) ด้วย)
        self.failed_page_samples = {}     # Page Addr -> First Mismatch detail
        self.tested_sectors = set()       # Set of tested sector indices
        self.tested_pages = set()         # Set of tested page indices (ใช้กับ Bitmap โหมด Page)
        self.result_partial = False       # ผลทดสอบล่าสุดไม่ครบ (ถูก STOP / timeout / error)
        self.last_test_time = None        # เวลา (epoch) ของผลทดสอบล่าสุด
        self.device_name = ""             # ชื่อรุ่นจาก JEDEC ID (ใช้ในหัวภาพ export)
        self.jedec_id_str = ""

        # Flash Bitmap state: เก็บตำแหน่งที่เลือกเป็น "address" เดียว แล้วคำนวณ sector/page จาก address
        self.bitmap_mode = BITMAP_MODE_SECTOR
        self.selected_bitmap_addr = 0
        self._bm_fail_set = set()         # cache: index (ตามโหมด) ที่เสีย
        self._bm_tested_set = set()       # cache: index (ตามโหมด) ที่ทดสอบแล้ว
        self._bm_sector_fail_cnt = {}     # cache: sector -> จำนวน page ที่เสีย
        self._bm_sel_idx = None           # index ที่ไฮไลต์อยู่ตอนนี้
        self._bm_mode_rendered = None     # โหมดที่ cache สร้างไว้

        # เก็บทั้ง pattern และ "ช่วง address" ที่ verify จริง ใช้ไฮไลต์ใน Hex Viewer
        self.last_verified_pat_type = None
        self.last_verified_custom_hex = "AA"
        self.last_verified_range = None   # (start_addr, end_addr_exclusive)

        # Loop Test State Storage
        self.loop_running = False
        self.loop_pass_cnt = 0
        self.loop_fail_cnt = 0
        self.loop_current_iter = 0

        self.bitmap_rects = {}  # idx -> canvas rect ID
        self.bitmap_texts = {}  # idx -> canvas text ID (เฉพาะโหมด Sector)

        style = ttk.Style()
        style.theme_use('clam')

        # =========================================================================
        # TOP HEADER: SYSTEM CONNECTION & HARDWARE DIAGNOSTICS
        # =========================================================================
        top_bar = ttk.LabelFrame(root, text=" 🔌 Connection & SPI Settings ")
        top_bar.pack(fill="x", padx=10, pady=5)

        row0 = ttk.Frame(top_bar)
        row0.pack(fill="x", padx=5, pady=4)

        ttk.Label(row0, text="Port:").pack(side="left", padx=2)
        self.port_cb = ttk.Combobox(row0, width=10, state="readonly")
        self.port_cb.pack(side="left", padx=2)

        btn_refresh = ttk.Button(row0, text="Refresh Ports", command=self.refresh_ports)
        btn_refresh.pack(side="left", padx=2)

        self.btn_connect = ttk.Button(row0, text="Connect", command=self.toggle_connection)
        self.btn_connect.pack(side="left", padx=2)

        btn_reset_ui = ttk.Button(row0, text="🔄 Reset UI", command=self.cmd_reset_ui_app)
        btn_reset_ui.pack(side="left", padx=(6, 2))

        btn_new_chip = ttk.Button(row0, text="🆕 New Chip", command=self.cmd_new_chip)
        btn_new_chip.pack(side="left", padx=2)

        self.led_canvas = tk.Canvas(row0, width=16, height=16, highlightthickness=0)
        self.led_canvas.pack(side="left", padx=(8, 2))
        self.led_circle = self.led_canvas.create_oval(2, 2, 14, 14, fill="#FF3B30", outline="#B30000")

        self.lbl_status = ttk.Label(row0, text="Disconnected", font=("Segoe UI", 9, "bold"), foreground="#FF3B30")
        self.lbl_status.pack(side="left", padx=2)

        ttk.Label(row0, text="SPI Speed:").pack(side="left", padx=(10, 2))
        self.freq_cb = ttk.Combobox(row0, width=8, state="readonly")
        self.freq_cb['values'] = ["1 MHz", "5 MHz", "10 MHz", "20 MHz", "40 MHz"]
        self.freq_cb.current(2)
        self.freq_cb.pack(side="left", padx=2)
        self.freq_cb.bind("<<ComboboxSelected>>", self.on_freq_changed)

        prog_frame = ttk.Frame(row0)
        prog_frame.pack(side="right", padx=5)

        self.progress_var = tk.DoubleVar()
        self.progressbar = ttk.Progressbar(prog_frame, variable=self.progress_var, maximum=100, length=120)
        self.progressbar.pack(side="left", padx=2)

        self.lbl_progress = ttk.Label(prog_frame, text="0%", font=("Segoe UI", 9, "bold"), width=4)
        self.lbl_progress.pack(side="left", padx=2)

        btn_stop = tk.Button(prog_frame, text="⛔ STOP", command=self.cmd_stop, bg="#FF3B30", fg="white", font=("Segoe UI", 8, "bold"), relief="flat", padx=8)
        btn_stop.pack(side="left", padx=(5, 2))

        # Register Diagnostics Sub-bar
        row1 = ttk.Frame(top_bar)
        row1.pack(fill="x", padx=5, pady=(2, 4))

        ttk.Button(row1, text="Read JEDEC ID", command=self.cmd_read_id).pack(side="left", padx=2)
        ttk.Button(row1, text="Unlock Protection", command=self.cmd_unlock).pack(side="left", padx=2)
        ttk.Button(row1, text="Read Registers", command=self.cmd_read_regs).pack(side="left", padx=2)

        jedec_info_frame = ttk.Frame(row1)
        jedec_info_frame.pack(side="left", padx=(12, 6))

        self.lbl_jedec = ttk.Label(jedec_info_frame, text="JEDEC ID: -- -- --", font=("Consolas", 9, "bold"))
        self.lbl_jedec.pack(anchor="w")

        self.lbl_device = ttk.Label(jedec_info_frame, text="Device: --", font=("Segoe UI", 8, "italic"), foreground="#444444")
        self.lbl_device.pack(anchor="w")

        self.lbl_lock_status = ttk.Label(row1, text="🔒 Protection: LOCKED", font=("Segoe UI", 9, "bold"), foreground="#FF3B30")
        self.lbl_lock_status.pack(side="left", padx=(12, 6))

        self.lbl_stat_reg = ttk.Label(row1, text="SR(0x05): --", font=("Consolas", 9))
        self.lbl_stat_reg.pack(side="left", padx=6)

        self.lbl_cfg_reg = ttk.Label(row1, text="CR(0x35): --", font=("Consolas", 9))
        self.lbl_cfg_reg.pack(side="left", padx=6)

        self.lbl_phase = ttk.Label(row1, text="[ State: IDLE ]", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_phase.pack(side="right", padx=5)

        # =========================================================================
        # TAB SYSTEM ARCHITECTURE
        # =========================================================================
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=5)
        self.notebook.bind("<<NotebookTabChanged>>", self.on_tab_changed)

        self.tab_ops = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_ops, text=" ⚡ Memory Operations ")
        self.setup_tab_ops()

        self.tab_fa = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_fa, text=" 📊 Failure Analysis ")
        self.setup_tab_fa()

        self.tab_bitmap = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_bitmap, text=" 🗺️ Flash Bitmap ")
        self.setup_tab_bitmap()

        self.tab_hex = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_hex, text=" 🔍 Hex Viewer ")
        self.setup_tab_hex()

        self.tab_loop = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_loop, text=" 🔁 Loop ")
        self.setup_tab_loop()

        self.tab_io = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_io, text=" 📦 Import / Export ")
        self.setup_tab_io()

        self.refresh_ports()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.ui_ready = True

    # =========================================================================
    # CHIP SIZE HELPERS
    # =========================================================================
    @staticmethod
    def fmt_size(n):
        """ แสดงขนาดชิปเป็น MB (>= 1MB) หรือ KB (เช่น 512KB ของ SST25PF040C) """
        return f"{n // 0x100000}MB" if n >= 0x100000 else f"{n // 1024}KB"

    @property
    def n_sectors(self):
        return self.chip_size // 4096

    @property
    def n_pages(self):
        return self.chip_size // 256

    @property
    def chip_label(self):
        return self.fmt_size(self.chip_size)

    def apply_chip_size(self, size):
        """ ปรับทุกอย่างที่ผูกกับขนาดชิป (เรียกหลัง Read ID สำเร็จ) """
        if size == self.chip_size:
            return
        self.chip_size = size
        full = f"Entire Chip ({self.chip_label})"
        self.scope_cb['values'] = ["Selected Range", full]
        if "Entire" in self.scope_cb.get():
            self.scope_cb.set(full)
        self.btn_io_full.config(text=f"Full Chip ({self.chip_label})")
        self.selected_bitmap_addr = 0
        self.clear_fa_data()
        self.update_fa_table_data()
        self.render_bitmap_grid()
        self.set_active_target(0, 4096)
        self.sync_target_to_ops_ui()

    # =========================================================================
    # COMMON HELPERS
    # =========================================================================
    def on_close(self):
        self.closing = True
        self.stop_requested = True
        self.loop_running = False
        self._close_tries = getattr(self, "_close_tries", 0) + 1
        if (self.busy or self.job_running) and self._close_tries < 25:  # รอสูงสุด ~5 วินาที
            # รอให้คำสั่งที่กำลังรันอยู่จบก่อน แล้วค่อยปิด
            self.root.after(200, self.on_close)
            return
        try:
            if self.ser and self.ser.is_open:
                self.ser.close()
        except Exception:
            pass
        self.root.destroy()

    def is_connected(self):
        return bool(self.ser and self.ser.is_open)

    def ensure_idle(self):
        """ กันสั่งงานซ้อน (root.update() ทำให้กดปุ่มอื่นได้ระหว่างรัน) """
        if self.busy or self.loop_running or self.job_running:
            messagebox.showwarning("Busy", "มีงานกำลังทำงานอยู่ กรุณารอให้เสร็จหรือกด STOP ก่อนครับ")
            return False
        return True

    def check_unlocked(self):
        if self.is_unlocked:
            return True
        return messagebox.askyesno(
            "🔒 Protection is LOCKED",
            "ยังไม่ได้กด 'Unlock Protection' การเขียน/ลบอาจไม่สำเร็จ\nต้องการดำเนินการต่อหรือไม่?",
            default="no")

    def validate_target(self):
        if self.target_len <= 0 or self.target_hex_addr + self.target_len > self.chip_size:
            messagebox.showerror("Error", f"Address + Length เกินขนาด chip ({self.chip_label}) หรือ Length เป็น 0")
            return False
        return True

    def read_target_entries(self, addr_entry, len_entry=None):
        """ อ่าน + validate address/length จากช่องกรอกก่อนตั้ง target (ไม่ clamp เงียบๆ)
            len_entry=None -> ตรวจเฉพาะ address (เช่น Erase Sector) """
        try:
            addr = int(addr_entry.get().strip(), 16)
        except ValueError:
            messagebox.showerror("Error", "Invalid Hex Address format")
            return False
        if addr < 0 or addr >= self.chip_size:
            messagebox.showerror("Error", f"Address 0x{addr:X} เกินขนาด chip (0x000000 - 0x{self.chip_size - 1:06X})")
            return False

        if len_entry is not None:
            ln = len_entry.get().strip()
            if not ln.isdigit():
                messagebox.showerror("Error", "Length ต้องเป็นตัวเลขจำนวนเต็ม")
                return False
            self.target_len = int(ln)
            self.target_hex_addr = addr
            self.update_target_info_labels()
            return self.validate_target()

        self.target_hex_addr = addr
        self.update_target_info_labels()
        return True

    @staticmethod
    def normalize_hex_byte(s, default="AA"):
        try:
            return f"{int(str(s).strip(), 16) & 0xFF:02X}"
        except ValueError:
            return default

    @staticmethod
    def parse_verify_fail(resp):
        parts = resp.split(":")
        cnt = parts[2] if len(parts) > 2 else "?"
        where = parts[3] if len(parts) > 3 else "?"
        return cnt, where

    def set_verified(self, pat_type, custom_hex, addr, length):
        self.last_verified_pat_type = pat_type
        self.last_verified_custom_hex = custom_hex
        self.last_verified_range = (addr, addr + length)

    def clear_verified(self):
        self.last_verified_pat_type = None
        self.last_verified_range = None

    def mark_tested(self, addr, length):
        """ มาร์กทั้งระดับ sector และ page (Bitmap โหมด Page ต้องใช้ระดับ page จริง) """
        if length <= 0:
            return
        last = addr + length - 1
        self.tested_sectors.update(range(addr // 4096, last // 4096 + 1))
        self.tested_pages.update(range(addr // 256, last // 256 + 1))
        self.last_test_time = time.time()

    def mark_all_tested(self):
        """ ใช้หลังทดสอบทั้งชิป (Sweep / Full-chip verify) """
        self.tested_sectors.update(range(self.n_sectors))
        self.tested_pages.update(range(self.n_pages))
        self.last_test_time = time.time()

    def update_lock_ui(self, is_unlocked):
        self.is_unlocked = is_unlocked
        if is_unlocked:
            self.lbl_lock_status.config(text="🔓 Protection: UNLOCKED", foreground="#34C759")
        else:
            self.lbl_lock_status.config(text="🔒 Protection: LOCKED", foreground="#FF3B30")

    def check_jedec_requirement(self):
        if not self.ensure_idle():
            return False
        if not self.jedec_read_valid:
            messagebox.showwarning("⚠️ Warning: Must Read JEDEC ID First",
                                   "กรุณากดปุ่ม 'Read JEDEC ID' เพื่อตรวจสอบ IC ก่อนเริ่มทำรายการครับ!")
            return False
        return True

    def cmd_reset_ui_app(self):
        self.stop_requested = False
        self.jedec_read_valid = False
        self.loop_running = False
        self.update_lock_ui(False)
        self.lbl_jedec.config(text="JEDEC ID: -- -- --")
        self.lbl_device.config(text="Device: -- (กด Read JEDEC ID ใหม่)", foreground="#FF9500")
        self.lbl_stat_reg.config(text="SR(0x05): --")
        self.lbl_cfg_reg.config(text="CR(0x35): --")
        if self.ser and self.ser.is_open:
            try:
                self.ser.reset_input_buffer()
                self.ser.reset_output_buffer()
            except Exception:
                pass
        self.update_progress(0)
        self.update_phase_status("[ State: IDLE ]")
        self.ops_log("[SYSTEM] 🔄 UI App & Serial Buffer refreshed and reset to IDLE.")

    def cmd_new_chip(self):
        """ 🆕 ล้างสถานะทั้งหมดที่ผูกกับชิปตัวเดิม และบังคับให้ยืนยัน JEDEC ID ใหม่ """
        if not self.ensure_idle():
            return

        if self.failed_pages and self.fa_unsaved:
            ans = messagebox.askyesnocancel(
                "🆕 New Chip",
                "มีผล Failure Analysis ของชิปตัวเดิมที่ยังไม่ได้ Export\n"
                "ต้องการ Export ก่อนหรือไม่?\n\n"
                "Yes = Export ก่อน  |  No = ทิ้งผล  |  Cancel = ยกเลิก")
            if ans is None:
                return
            if ans:
                self.cmd_export_fa_report()
                if self.fa_unsaved:  # ผู้ใช้ยกเลิกหน้าต่างบันทึก หรือบันทึกไม่สำเร็จ
                    return

        # --- ล้างข้อมูลผลทดสอบ ---
        self.clear_fa_data()
        self.update_fa_table_data()
        self.lbl_fa_status.config(text="STATUS: UNTESTED / NO ERRORS RECORDED", foreground="#007ACC")
        self.clear_verified()
        self.last_verified_custom_hex = "AA"

        self.selected_bitmap_addr = 0
        self.render_bitmap_grid()

        self.reset_loop_stats()
        self.loop_log("------------------------------------------")
        self.loop_log("🆕 NEW CHIP — statistics reset")
        self.loop_log("------------------------------------------")
        self.ops_log("\n------------------------------------------")
        self.ops_log("🆕 [NEW CHIP] ล้างสถานะของชิปตัวเดิมแล้ว — กรุณากด 'Read JEDEC ID' เพื่อยืนยันชิปตัวใหม่")
        self.ops_log("------------------------------------------")

        self.txt_hex_display.config(state="normal")
        self.txt_hex_display.delete('1.0', tk.END)
        self.txt_hex_display.config(state="disabled")

        # --- รีเซ็ต target กลับค่าเริ่มต้น แล้ว sync ทุกแท็บ ---
        self.target_hex_addr = 0x000000
        self.target_len = 4096
        self.sync_target_to_ops_ui()
        self.sync_target_to_loop_ui()
        self.ent_hex_jump.delete(0, tk.END)
        self.ent_hex_jump.insert(0, "0x000000")
        self.update_target_info_labels()

        # --- บังคับให้ Read ID + Unlock ใหม่ ---
        self.jedec_read_valid = False
        self.max_spi_mhz = None
        self.update_lock_ui(False)
        self.lbl_jedec.config(text="JEDEC ID: -- -- --")
        self.lbl_device.config(text="Device: -- (รอยืนยันชิปใหม่: กด Read JEDEC ID)", foreground="#FF9500")
        self.device_name = ""
        self.jedec_id_str = ""
        self.lbl_stat_reg.config(text="SR(0x05): --")
        self.lbl_cfg_reg.config(text="CR(0x35): --")

        if self.is_connected():
            try:
                self.ser.reset_input_buffer()
            except Exception:
                pass
        self.stop_requested = False
        self.update_progress(0)
        self.update_phase_status("[ State: IDLE ]")

    def update_phase_status(self, text):
        self.lbl_phase.config(text=text)
        self.root.update_idletasks()

    def cmd_stop(self):
        self.stop_requested = True
        self.loop_running = False
        if self.ser and self.ser.is_open:
            try:
                self.ser.write(b"STOP\n")
                self.ops_log("[SYSTEM] ⛔ Stop command sent to ESP32!")
                self.loop_log("[LOOP ENGINE] ⛔ Stop requested by user.")
            except Exception as e:
                self.ops_log(f"[ERROR] Failed to send STOP command: {e}")

    def drain_after_stop(self, wait=1.0):
        """ รอ ABORTED จาก ESP32 แล้วเคลียร์ buffer กันไปรบกวนคำสั่งถัดไป """
        try:
            buf = bytearray()
            end = time.time() + wait
            while time.time() < end:
                line = self.read_line(self.ser, buf)
                if line == "ABORTED":
                    break
            self.ser.reset_input_buffer()
        except Exception:
            pass

    def update_progress(self, pct):
        self.progress_var.set(pct)
        self.lbl_progress.config(text=f"{pct}%")
        self.root.update_idletasks()

    def set_led_status(self, connected):
        if connected:
            self.led_canvas.itemconfig(self.led_circle, fill="#34C759", outline="#1D8339")
            self.lbl_status.config(text="Connected", foreground="#34C759")
            self.btn_connect.config(text="Disconnect")
        else:
            self.led_canvas.itemconfig(self.led_circle, fill="#FF3B30", outline="#B30000")
            self.lbl_status.config(text="Disconnected", foreground="#FF3B30")
            self.btn_connect.config(text="Connect")
            self.update_progress(0)
            self.update_phase_status("[ State: IDLE ]")
            self.jedec_read_valid = False
            self.max_spi_mhz = None
            self.fw_caps = set()
            self.update_lock_ui(False)

    def handle_disconnect(self, err=None):
        """ สาย USB หลุด/พอร์ตพัง -> หยุด loop, ปิดพอร์ต, เคลียร์ self.ser """
        self.loop_running = False
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.ser = None
        if self.closing:
            return
        if err is not None:
            self.ops_log(f"[ERROR] Communication failure: {err}")
            self.loop_log(f"🔌 [ERROR] Communication failure: {err}")
        self.set_led_status(False)

    # -------------------------------------------------------------------------
    # SERIAL LINE READER (สะสม buffer จนเจอ '\n' ไม่ตัดบรรทัดตอน timeout)
    # -------------------------------------------------------------------------
    @staticmethod
    def read_line(ser, buf):
        while True:
            i = buf.find(b"\n")
            if i >= 0:
                line = bytes(buf[:i])
                del buf[:i + 1]
                return line.decode('utf-8', errors='ignore').strip()
            chunk = ser.read(max(1, ser.in_waiting))
            if not chunk:
                return ""  # timeout: ข้อมูลที่ยังไม่ครบบรรทัดยังเก็บอยู่ใน buf
            buf.extend(chunk)

    def set_active_target(self, addr, length=None):
        """ Global Central Target Handler (clamp เฉพาะใช้กับการนำทาง/พิมพ์ระหว่างกรอก
            การสั่งงานจริงต้องผ่าน read_target_entries ที่ validate ก่อน) """
        self.target_hex_addr = max(0, min(addr, self.chip_size - 1))
        if length is not None:
            self.target_len = length
        self.update_target_info_labels()

    def update_target_info_labels(self):
        addr = self.target_hex_addr
        sec = addr // 4096
        page = addr // 256
        info_str = f"Sector: {sec} (0-{self.n_sectors - 1})  |  Page: {page} (0-{self.n_pages - 1})"

        if hasattr(self, 'lbl_ops_sec_page'):
            self.lbl_ops_sec_page.config(text=info_str)
        if hasattr(self, 'lbl_hex_sec_page'):
            self.lbl_hex_sec_page.config(text=info_str)
            end_addr = addr + self.bytes_per_hex_view - 1
            self.lbl_hex_page_info.config(text=f"Range: 0x{addr:06X} - 0x{end_addr:06X}")
            self.update_fail_nav_label()
        if hasattr(self, 'lbl_io_sec_page'):
            self.lbl_io_sec_page.config(text=info_str)
        if hasattr(self, 'lbl_loop_sec_page'):
            self.lbl_loop_sec_page.config(text=info_str)
            end_addr = addr + self.target_len - 1
            self.lbl_target_summary.config(text=f"🎯 ACTIVE TARGET: Range 0x{addr:06X} - 0x{end_addr:06X} ({self.target_len} Bytes)")

    def on_tab_changed(self, event=None):
        if not self.ui_ready:
            return
        selected_tab = self.notebook.tab(self.notebook.select(), "text").strip()
        if "Loop" in selected_tab:
            self.sync_target_to_loop_ui()
        elif "Hex Viewer" in selected_tab:
            self.ent_hex_jump.delete(0, tk.END)
            self.ent_hex_jump.insert(0, f"0x{self.target_hex_addr:06X}")
            self.update_target_info_labels()
        elif "Memory Operations" in selected_tab:
            self.sync_target_to_ops_ui()
        elif "Import / Export" in selected_tab:
            self.sync_target_to_io_ui()

    def sync_target_to_ops_ui(self):
        self.ent_addr.config(state="normal")
        self.ent_addr.delete(0, tk.END)
        self.ent_addr.insert(0, f"0x{self.target_hex_addr:06X}")
        self.ent_len.config(state="normal")
        self.ent_len.delete(0, tk.END)
        self.ent_len.insert(0, str(self.target_len))
        self.update_param_states()  # คืนสถานะ disable ถ้าเป็นโหมด full chip
        self.update_target_info_labels()

    def goto_hex_viewer(self, addr, length):
        """ ตั้งค่า target / ขนาด view / ช่อง address ให้เรียบร้อยก่อนโหลด """
        self.set_active_target(addr, length)
        if length >= 4096:
            self.hex_view_size_cb.current(1)
            self.bytes_per_hex_view = 4096
        else:
            self.hex_view_size_cb.current(0)
            self.bytes_per_hex_view = 256
        self.ent_hex_jump.delete(0, tk.END)
        self.ent_hex_jump.insert(0, f"0x{self.target_hex_addr:06X}")
        self.notebook.select(self.tab_hex)
        self.update_target_info_labels()
        self.load_hex_view_page()

    # =========================================================================
    # TAB 1: MEMORY OPERATIONS PANEL
    # =========================================================================
    def setup_tab_ops(self):
        cfg_frame = ttk.LabelFrame(self.tab_ops, text=" ⚙️ Operation & Memory Targeting Parameters ")
        cfg_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(cfg_frame, text="Operation Mode:").grid(row=0, column=0, padx=5, pady=6, sticky="e")
        self.op_mode_cb = ttk.Combobox(cfg_frame, width=24, state="readonly")
        self.op_mode_cb['values'] = [
            "Write Pattern",
            "Verify Pattern",
            "Erase Sector (4KB)",
            "All Patterns Sweep (Full Chip)"
        ]
        self.op_mode_cb.current(0)
        self.op_mode_cb.grid(row=0, column=1, padx=5, pady=6, sticky="w")
        self.op_mode_cb.bind("<<ComboboxSelected>>", self.update_param_states)

        ttk.Label(cfg_frame, text="Scope:").grid(row=0, column=2, padx=5, pady=6, sticky="e")
        self.scope_cb = ttk.Combobox(cfg_frame, width=18, state="readonly")
        self.scope_cb['values'] = ["Selected Range", f"Entire Chip ({self.chip_label})"]
        self.scope_cb.current(0)
        self.scope_cb.grid(row=0, column=3, padx=5, pady=6, sticky="w")
        self.scope_cb.bind("<<ComboboxSelected>>", self.update_param_states)

        ttk.Label(cfg_frame, text="Address (Hex):").grid(row=1, column=0, padx=5, pady=6, sticky="e")
        self.ent_addr = ttk.Entry(cfg_frame, width=12)
        self.ent_addr.insert(0, "0x000000")
        self.ent_addr.grid(row=1, column=1, padx=5, pady=6, sticky="w")
        self.ent_addr.bind("<KeyRelease>", self.on_ops_addr_input)

        ttk.Label(cfg_frame, text="Length (Bytes):").grid(row=1, column=2, padx=5, pady=6, sticky="e")
        self.ent_len = ttk.Entry(cfg_frame, width=12)
        self.ent_len.insert(0, "4096")
        self.ent_len.grid(row=1, column=3, padx=5, pady=6, sticky="w")
        self.ent_len.bind("<KeyRelease>", self.on_ops_len_input)

        self.lbl_ops_sec_page = ttk.Label(cfg_frame, text="Sector: 0 (0-511)  |  Page: 0 (0-8191)", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_ops_sec_page.grid(row=1, column=4, padx=15, pady=6, sticky="w")

        ttk.Label(cfg_frame, text="Pattern Type:").grid(row=2, column=0, padx=5, pady=6, sticky="e")
        self.pat_cb = ttk.Combobox(cfg_frame, width=24, state="readonly")
        self.pat_cb['values'] = [
            "0: All 0xFF",
            "1: All 0x00",
            "2: All 0xAA",
            "3: All 0x55",
            "4: Custom Hex",
            "5: Pseudo-Random",
            "6: Alt 0xAA / 0x55",
            "7: Inc (0x00-0xFF)"
        ]
        self.pat_cb.current(0)
        self.pat_cb.grid(row=2, column=1, padx=5, pady=6, sticky="w")
        self.pat_cb.bind("<<ComboboxSelected>>", self.on_pattern_changed)

        ttk.Label(cfg_frame, text="Custom Hex (0x):").grid(row=2, column=2, padx=5, pady=6, sticky="e")
        self.ent_custom_hex = ttk.Entry(cfg_frame, width=12, state="disabled")
        self.ent_custom_hex.insert(0, "AA")
        self.ent_custom_hex.grid(row=2, column=3, padx=5, pady=6, sticky="w")

        act_frame = ttk.LabelFrame(self.tab_ops, text=" 🚀 Action Launchers ")
        act_frame.pack(fill="x", padx=10, pady=4)

        btn_exec = ttk.Button(act_frame, text="▶ Execute Selected Operation", command=self.cmd_execute_action)
        btn_exec.pack(side="left", padx=6, pady=6)

        btn_all_pat = ttk.Button(act_frame, text="🔥 Run All Patterns Sweep", command=self.run_all_pattern_sweep_engine)
        btn_all_pat.pack(side="left", padx=6, pady=6)

        btn_chip_erase = ttk.Button(act_frame, text="💥 Erase Full Chip", command=self.cmd_standalone_erase_chip)
        btn_chip_erase.pack(side="left", padx=6, pady=6)

        btn_clear = ttk.Button(act_frame, text="🧹 Clear Log", command=self.cmd_clear_log)
        btn_clear.pack(side="right", padx=6, pady=6)

        log_frame = ttk.LabelFrame(self.tab_ops, text=" 📜 Operation Output Log ")
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)

        self.txt_ops_log = scrolledtext.ScrolledText(log_frame, font=("Consolas", 9), state="disabled")
        self.txt_ops_log.pack(fill="both", expand=True, padx=5, pady=5)

    def on_ops_addr_input(self, event=None):
        val = self.ent_addr.get().strip()
        try:
            addr = int(val, 16)
            self.set_active_target(addr)
        except ValueError:
            pass

    def on_ops_len_input(self, event=None):
        val = self.ent_len.get().strip()
        if val.isdigit():
            self.target_len = int(val)
            self.update_target_info_labels()

    def update_param_states(self, event=None):
        mode = self.op_mode_cb.get()
        scope = self.scope_cb.get()
        if "Erase Sector" in mode and "Entire" in scope:
            self.scope_cb.set("Selected Range")   # Erase Sector ลบทีละ sector เท่านั้น
            scope = "Selected Range"
        is_full_chip = ("Entire Chip" in scope) or ("Sweep" in mode)

        if is_full_chip:
            self.ent_addr.config(state="disabled")
            self.ent_len.config(state="disabled")
        else:
            self.ent_addr.config(state="normal")
            self.ent_len.config(state="normal")

        if "Sweep" in mode:
            self.scope_cb.set(f"Entire Chip ({self.chip_label})")
            self.pat_cb.config(state="disabled")
        else:
            self.pat_cb.config(state="readonly")

    def on_pattern_changed(self, event=None):
        pat_idx = self.pat_cb.get().split(":")[0]
        if pat_idx == "4":
            self.ent_custom_hex.config(state="normal")
        else:
            self.ent_custom_hex.config(state="disabled")

    # =========================================================================
    # TAB 2: DEDICATED FAILURE ANALYSIS TAB
    # =========================================================================
    def setup_tab_fa(self):
        summary_frame = ttk.LabelFrame(self.tab_fa, text=" 📈 Verification Yield & Failure Overview ")
        summary_frame.pack(fill="x", padx=10, pady=5)

        sub_grid = ttk.Frame(summary_frame)
        sub_grid.pack(fill="x", padx=10, pady=5)

        self.lbl_fa_status = ttk.Label(sub_grid, text="STATUS: UNTESTED / NO ERRORS RECORDED", font=("Segoe UI", 10, "bold"), foreground="#007ACC")
        self.lbl_fa_status.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))

        ttk.Label(sub_grid, text="Failed Pages:").grid(row=1, column=0, sticky="e", padx=4)
        self.lbl_fa_failed_pages = ttk.Label(sub_grid, text=f"0 / {self.n_pages:,} Pages", font=("Consolas", 9, "bold"))
        self.lbl_fa_failed_pages.grid(row=1, column=1, sticky="w", padx=4)

        ttk.Label(sub_grid, text="Impacted Sectors:").grid(row=1, column=2, sticky="e", padx=4)
        self.lbl_fa_failed_sectors = ttk.Label(sub_grid, text=f"0 / {self.n_sectors:,} Sectors", font=("Consolas", 9, "bold"))
        self.lbl_fa_failed_sectors.grid(row=1, column=3, sticky="w", padx=4)

        ttk.Label(sub_grid, text="Total Mismatch Bytes:").grid(row=2, column=0, sticky="e", padx=4)
        self.lbl_fa_total_bytes = ttk.Label(sub_grid, text="0 Bytes", font=("Consolas", 9, "bold"))
        self.lbl_fa_total_bytes.grid(row=2, column=1, sticky="w", padx=4)

        ttk.Label(sub_grid, text="Chip Defect Rate:").grid(row=2, column=2, sticky="e", padx=4)
        self.lbl_fa_defect_rate = ttk.Label(sub_grid, text="0.00 %", font=("Segoe UI", 9, "bold"), foreground="#34C759")
        self.lbl_fa_defect_rate.grid(row=2, column=3, sticky="w", padx=4)

        table_frame = ttk.LabelFrame(self.tab_fa, text=" 📋 Detailed Failing Pages Directory ")
        table_frame.pack(fill="both", expand=True, padx=10, pady=5)

        columns = ("idx", "sector", "page", "addr", "err_count", "sample")
        self.fa_tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")

        self.fa_tree.heading("idx", text="#", anchor="center")
        self.fa_tree.heading("sector", text="Sector No.", anchor="center")
        self.fa_tree.heading("page", text="Page No.", anchor="center")
        self.fa_tree.heading("addr", text="Start Hex Address", anchor="center")
        self.fa_tree.heading("err_count", text="Mismatch Bytes", anchor="center")
        self.fa_tree.heading("sample", text="First Error Sample Detail", anchor="w")

        self.fa_tree.column("idx", width=40, anchor="center")
        self.fa_tree.column("sector", width=100, anchor="center")
        self.fa_tree.column("page", width=100, anchor="center")
        self.fa_tree.column("addr", width=140, anchor="center")
        self.fa_tree.column("err_count", width=120, anchor="center")
        self.fa_tree.column("sample", width=340, anchor="w")

        tree_scroll_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.fa_tree.yview)
        tree_scroll_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.fa_tree.xview)
        self.fa_tree.configure(yscrollcommand=tree_scroll_y.set, xscrollcommand=tree_scroll_x.set)

        tree_scroll_y.pack(side="right", fill="y")
        tree_scroll_x.pack(side="bottom", fill="x")
        self.fa_tree.pack(fill="both", expand=True)

        self.fa_tree.bind("<Double-1>", self.on_fa_tree_double_click)

        action_bar = ttk.Frame(self.tab_fa)
        action_bar.pack(fill="x", padx=10, pady=5)

        btn_inspect = ttk.Button(action_bar, text="🔍 Inspect Selected in Hex Viewer", command=self.cmd_inspect_fa_tree_selection)
        btn_inspect.pack(side="left", padx=4)

        btn_export = ttk.Button(action_bar, text="💾 Export FA Report (.csv)", command=self.cmd_export_fa_report)
        btn_export.pack(side="right", padx=4)

    def record_fail_line(self, line):
        """ parse FAIL_ADDR แบบทนทาน + นับจำนวน mismatch จริง (ไม่ hard-code 256)
            รองรับ  FAIL_ADDR:addr:detail          (นับ +1 ต่อบรรทัด)
                    FAIL_ADDR:addr:count:detail    (ใช้ count จาก firmware) """
        parts = line.split(":", 3)
        if len(parts) < 2:
            return
        addr_hex = parts[1]
        count = 1
        detail = "Mismatch"
        if len(parts) >= 4 and parts[2].isdigit():
            count = int(parts[2])
            detail = parts[3]
        elif len(parts) >= 3:
            detail = ":".join(parts[2:])

        try:
            addr_val = int(addr_hex, 16)
        except ValueError:
            return

        page_addr = addr_val & ~0xFF
        self.tested_sectors.add(addr_val // 4096)
        self.tested_pages.add(addr_val // 256)
        self.last_test_time = time.time()
        self.fa_unsaved = True

        if page_addr not in self.failed_page_err_counts:
            self.failed_pages.append(page_addr)
            self.failed_page_err_counts[page_addr] = 0
            self.failed_page_samples[page_addr] = f"@{addr_hex} {detail}"
        self.failed_page_err_counts[page_addr] = min(256, self.failed_page_err_counts[page_addr] + count)

    def clear_fa_data(self):
        self.failed_pages.clear()
        self.failed_page_err_counts.clear()
        self.failed_page_samples.clear()
        self.tested_sectors.clear()
        self.tested_pages.clear()
        self.result_partial = False
        self.last_test_time = None
        self.fa_unsaved = False

    def update_fa_table_data(self):
        for item in self.fa_tree.get_children():
            self.fa_tree.delete(item)
        self.refresh_fail_dropdown()

        if not self.failed_pages:
            # ขึ้น PASSED เฉพาะเมื่อมีการทดสอบเสร็จสมบูรณ์จริง
            if self.tested_sectors:
                self.lbl_fa_status.config(text="STATUS: VERIFICATION PASSED (0 ERRORS DETECTED)", foreground="#34C759")
            else:
                self.lbl_fa_status.config(text="STATUS: NO COMPLETE RESULT (aborted / not run)", foreground="#FF9500")
            self.lbl_fa_failed_pages.config(text=f"0 / {self.n_pages:,} Pages")
            self.lbl_fa_failed_sectors.config(text=f"0 / {self.n_sectors:,} Sectors")
            self.lbl_fa_total_bytes.config(text="0 Bytes")
            self.lbl_fa_defect_rate.config(text="0.00 %", foreground="#34C759")
            return

        total_failed_pages = len(self.failed_pages)
        impacted_sectors_set = set(p // 4096 for p in self.failed_pages)
        total_mismatch_bytes = sum(self.failed_page_err_counts.values())
        defect_rate = (total_mismatch_bytes / float(self.chip_size)) * 100.0

        self.lbl_fa_status.config(text=f"STATUS: VERIFICATION FAILED ({total_failed_pages} FAILING PAGES DETECTED)", foreground="#FF3B30")
        self.lbl_fa_failed_pages.config(text=f"{total_failed_pages:,} / {self.n_pages:,} Pages")
        self.lbl_fa_failed_sectors.config(text=f"{len(impacted_sectors_set):,} / {self.n_sectors:,} Sectors")
        self.lbl_fa_total_bytes.config(text=f"{total_mismatch_bytes:,} Bytes")
        self.lbl_fa_defect_rate.config(text=f"{defect_rate:.4f} %", foreground="#FF3B30")

        for idx, page_addr in enumerate(self.failed_pages):
            sec_num = page_addr // 4096
            page_num = page_addr // 256
            err_cnt = self.failed_page_err_counts.get(page_addr, 256)
            sample_str = self.failed_page_samples.get(page_addr, "Mismatch Detected")

            self.fa_tree.insert("", "end", iid=str(idx), values=(
                idx + 1,
                sec_num,
                page_num,
                f"0x{page_addr:06X}",
                f"{err_cnt} Bytes",
                sample_str
            ))

    def on_fa_tree_double_click(self, event=None):
        self.cmd_inspect_fa_tree_selection()

    def cmd_inspect_fa_tree_selection(self):
        selected = self.fa_tree.selection()
        if not selected:
            messagebox.showwarning("Notice", "Please select a failing page row from the table first!")
            return
        if not self.check_jedec_requirement():
            return

        idx = int(selected[0])
        if 0 <= idx < len(self.failed_pages):
            target_addr = self.failed_pages[idx]
            self.goto_hex_viewer(target_addr, 256)

    def cmd_export_fa_report(self):
        if not self.failed_pages:
            messagebox.showinfo("Notice", "No failure records available to export.")
            return

        filepath = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV UTF-8", "*.csv"), ("All Files", "*.*")],
            title="Export Failure Analysis Report"
        )
        if not filepath:
            return

        try:
            with open(filepath, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["Index", "Sector_No", "Page_No", "Hex_Address", "Mismatch_Bytes", "Error_Details"])
                for idx, page_addr in enumerate(self.failed_pages):
                    sec_num = page_addr // 4096
                    page_num = page_addr // 256
                    err_cnt = self.failed_page_err_counts.get(page_addr, 256)
                    sample_str = self.failed_page_samples.get(page_addr, "")
                    writer.writerow([idx + 1, sec_num, page_num, f"0x{page_addr:06X}", err_cnt, sample_str])
            self.fa_unsaved = False
            messagebox.showinfo("Success", f"FA Report exported successfully to:\n{filepath}")
        except Exception as e:
            messagebox.showerror("Error", f"Failed to export report: {e}")

    # =========================================================================
    # TAB 3: DEDICATED FLASH BITMAP TAB  (โหมด Sector / Page)
    # =========================================================================
    def setup_tab_bitmap(self):
        header_frame = ttk.LabelFrame(self.tab_bitmap, text=" 🗺️ Flash Memory Block Map ")
        header_frame.pack(fill="x", padx=10, pady=5)

        info_row = ttk.Frame(header_frame)
        info_row.pack(fill="x", padx=5, pady=4)

        ttk.Label(info_row, text="View:", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(2, 2))
        self.bitmap_mode_cb = ttk.Combobox(info_row, width=18, state="readonly")
        self.bitmap_mode_cb['values'] = ["Sector (4KB / cell)", "Page (256B / cell)"]
        self.bitmap_mode_cb.current(0)
        self.bitmap_mode_cb.pack(side="left", padx=(0, 10))
        self.bitmap_mode_cb.bind("<<ComboboxSelected>>", self.on_bitmap_mode_changed)

        ttk.Label(info_row, text="Legend: ", font=("Segoe UI", 9, "bold")).pack(side="left", padx=2)

        c_pass = tk.Canvas(info_row, width=14, height=14, highlightthickness=0)
        c_pass.pack(side="left", padx=2)
        c_pass.create_rectangle(0, 0, 14, 14, fill="#34C759", outline="#1D8339")
        ttk.Label(info_row, text="Pass / OK  ").pack(side="left")

        c_fail = tk.Canvas(info_row, width=14, height=14, highlightthickness=0)
        c_fail.pack(side="left", padx=2)
        c_fail.create_rectangle(0, 0, 14, 14, fill="#FF3B30", outline="#B30000")
        ttk.Label(info_row, text="Fail Mismatch  ").pack(side="left")

        c_untest = tk.Canvas(info_row, width=14, height=14, highlightthickness=0)
        c_untest.pack(side="left", padx=2)
        c_untest.create_rectangle(0, 0, 14, 14, fill="#333333", outline="#1A1A1A")
        ttk.Label(info_row, text="Untested / Blank  ").pack(side="left")

        btn_sync_map = ttk.Button(info_row, text="🔄 Refresh Grid", command=self.render_bitmap_grid)
        btn_sync_map.pack(side="left", padx=10)

        sel_row = ttk.Frame(header_frame)
        sel_row.pack(fill="x", padx=5, pady=(0, 2))
        self.lbl_bitmap_selected = ttk.Label(sel_row, text="Selected: -", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_bitmap_selected.pack(side="left", padx=5)

        hover_row = ttk.Frame(header_frame)
        hover_row.pack(fill="x", padx=5, pady=(0, 4))
        self.lbl_bitmap_hover = ttk.Label(hover_row, text="Hover: -", font=("Consolas", 9), foreground="#666666")
        self.lbl_bitmap_hover.pack(side="left", padx=5)

        self.bitmap_canvas_frame = ttk.LabelFrame(self.tab_bitmap, text=" Sector Memory Matrix ")
        self.bitmap_canvas_frame.pack(fill="both", expand=True, padx=10, pady=5)

        self.bitmap_canvas = tk.Canvas(self.bitmap_canvas_frame, bg="#1E1E1E", highlightthickness=0)

        bitmap_scroll_y = ttk.Scrollbar(self.bitmap_canvas_frame, orient="vertical", command=self.bitmap_canvas.yview)
        bitmap_scroll_x = ttk.Scrollbar(self.bitmap_canvas_frame, orient="horizontal", command=self.bitmap_canvas.xview)
        self.bitmap_canvas.configure(yscrollcommand=bitmap_scroll_y.set, xscrollcommand=bitmap_scroll_x.set)

        bitmap_scroll_y.pack(side="right", fill="y")
        bitmap_scroll_x.pack(side="bottom", fill="x")
        self.bitmap_canvas.pack(fill="both", expand=True, padx=5, pady=5)

        self.bitmap_canvas.bind("<Button-1>", self.on_bitmap_click)
        self.bitmap_canvas.bind("<Double-1>", self.on_bitmap_double_click)
        self.bitmap_canvas.bind("<Motion>", self.on_bitmap_motion)
        self.bitmap_canvas.bind("<Leave>", lambda e: self.lbl_bitmap_hover.config(text="Hover: -"))
        # ล้อเมาส์เลื่อนแนวตั้ง (Windows/macOS = <MouseWheel>, Linux = Button-4/5)
        self.bitmap_canvas.bind("<MouseWheel>", self.on_bitmap_wheel)
        self.bitmap_canvas.bind("<Button-4>", lambda e: self.bitmap_canvas.yview_scroll(-3, "units"))
        self.bitmap_canvas.bind("<Button-5>", lambda e: self.bitmap_canvas.yview_scroll(3, "units"))

        bottom_bar = ttk.Frame(self.tab_bitmap)
        bottom_bar.pack(fill="x", padx=10, pady=(5, 0))

        self.btn_inspect_map = ttk.Button(bottom_bar, text="🔍 Inspect Selected in Hex Viewer", command=self.cmd_inspect_bitmap_selection)
        self.btn_inspect_map.pack(side="left", padx=4)

        self.btn_export_map = ttk.Button(bottom_bar, text="🖼️ Export Image (.png)", command=self.cmd_export_bitmap_image)
        self.btn_export_map.pack(side="left", padx=4)

        self.bitmap_heatmap_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bottom_bar, text="Heatmap (severity)", variable=self.bitmap_heatmap_var).pack(side="left", padx=(8, 4))

        ttk.Label(bottom_bar, text="Note / Chip ID:").pack(side="left", padx=(8, 2))
        self.ent_bitmap_note = ttk.Entry(bottom_bar, width=34)
        self.ent_bitmap_note.pack(side="left", padx=2)

        tip_bar = ttk.Frame(self.tab_bitmap)
        tip_bar.pack(fill="x", padx=10, pady=(0, 5))
        self.lbl_bitmap_tip = ttk.Label(tip_bar, text="", font=("Segoe UI", 8, "italic"), foreground="#666666")
        self.lbl_bitmap_tip.pack(side="left", padx=5)

        self.render_bitmap_grid()

    # ---- layout / mapping helpers -----------------------------------------
    def bitmap_layout(self):
        """ ค่าเลย์เอาต์ของโหมดปัจจุบัน (ใช้ทั้งวาดและคลิก) + count/rows/ขนาด canvas """
        lay = dict(BITMAP_LAYOUTS[self.bitmap_mode])
        lay["count"] = self.chip_size // lay["unit"]
        lay["rows"] = -(-lay["count"] // lay["cols"])  # ceil
        lay["cell_w"] = lay["box_w"] + lay["pad_x"]
        lay["cell_h"] = lay["box_h"] + lay["pad_y"]
        lay["total_w"] = lay["start_x"] + lay["cols"] * lay["cell_w"] + 10
        lay["total_h"] = lay["start_y"] + lay["rows"] * lay["cell_h"] + 10
        return lay

    def bitmap_cell_xy(self, lay, idx):
        r, c = divmod(idx, lay["cols"])
        x1 = lay["start_x"] + c * lay["cell_w"]
        y1 = lay["start_y"] + r * lay["cell_h"]
        return x1, y1, x1 + lay["box_w"], y1 + lay["box_h"]

    def bitmap_hit(self, event):
        """ พิกัดเมาส์ -> index ของช่อง (หรือ None ถ้าอยู่นอกกริด) """
        lay = self.bitmap_layout()
        x = self.bitmap_canvas.canvasx(event.x)
        y = self.bitmap_canvas.canvasy(event.y)
        c = int((x - lay["start_x"]) // lay["cell_w"])
        r = int((y - lay["start_y"]) // lay["cell_h"])
        if 0 <= c < lay["cols"] and 0 <= r < lay["rows"]:
            idx = r * lay["cols"] + c
            if idx < lay["count"]:
                return idx
        return None

    def _bm_build_caches(self):
        """ สร้าง set สำหรับค้นหาเร็ว O(1) ตามโหมดปัจจุบัน """
        unit = BITMAP_LAYOUTS[self.bitmap_mode]["unit"]
        self._bm_fail_set = set(p // unit for p in self.failed_pages)
        self._bm_tested_set = self.tested_pages if self.bitmap_mode == BITMAP_MODE_PAGE else self.tested_sectors
        cnt = {}
        for p in self.failed_pages:
            cnt[p // 4096] = cnt.get(p // 4096, 0) + 1
        self._bm_sector_fail_cnt = cnt
        self._bm_mode_rendered = self.bitmap_mode

    def bitmap_status(self, idx):
        if idx in self._bm_fail_set:
            return "fail"
        if idx in self._bm_tested_set:
            return "pass"
        return "untested"

    @staticmethod
    def bitmap_status_text(status):
        return {"fail": "🔴 FAILED", "pass": "🟢 PASSED", "untested": "⬜ UNTESTED"}[status]

    @staticmethod
    def _bm_colors(status, selected):
        if status == "fail":
            fill, outline = "#FF3B30", "#B30000"
        elif status == "pass":
            fill, outline = "#34C759", "#1D8339"
        else:
            fill, outline = "#333333", "#555555"
        if selected:
            outline = "#FFCC00"
        return fill, outline, (2 if selected else 1)

    def _bm_apply_style(self, idx, selected):
        """ เปลี่ยนสไตล์ของช่องเดียวด้วย itemconfig (ไม่วาดใหม่ทั้งหมด) """
        rid = self.bitmap_rects.get(idx)
        if rid is None:
            return
        status = self.bitmap_status(idx)
        fill, outline, width = self._bm_colors(status, selected)
        self.bitmap_canvas.itemconfig(rid, fill=fill, outline=outline, width=width)
        tid = self.bitmap_texts.get(idx)
        if tid is not None:
            lit = status != "untested" or selected
            self.bitmap_canvas.itemconfig(tid, fill="#FFFFFF" if lit else "#888888")

    def render_bitmap_grid(self):
        lay = self.bitmap_layout()
        self._bm_build_caches()
        self.bitmap_canvas.delete("all")
        self.bitmap_rects.clear()
        self.bitmap_texts.clear()

        unit = lay["unit"]
        self.selected_bitmap_addr = max(0, min(self.selected_bitmap_addr, self.chip_size - 1)) & ~(unit - 1)
        sel_idx = self.selected_bitmap_addr // unit
        self._bm_sel_idx = sel_idx
        show_text = lay["show_text"]

        for idx in range(lay["count"]):
            x1, y1, x2, y2 = self.bitmap_cell_xy(lay, idx)
            selected = (idx == sel_idx)
            status = self.bitmap_status(idx)
            fill, outline, width = self._bm_colors(status, selected)
            self.bitmap_rects[idx] = self.bitmap_canvas.create_rectangle(
                x1, y1, x2, y2, fill=fill, outline=outline, width=width)
            if show_text:
                lit = status != "untested" or selected
                self.bitmap_texts[idx] = self.bitmap_canvas.create_text(
                    x1 + lay["box_w"] // 2, y1 + lay["box_h"] // 2, text=str(idx),
                    fill="#FFFFFF" if lit else "#888888", font=("Consolas", 7, "bold"))

        self.bitmap_canvas.config(scrollregion=(0, 0, lay["total_w"], lay["total_h"]))

        if self.bitmap_mode == BITMAP_MODE_PAGE:
            title = f" Page Memory Matrix ({lay['cols']} Columns, 256B / cell, {lay['count']:,} pages) "
            tip = "💡 คลิก = เลือก page | ดับเบิลคลิก = เปิด Hex Viewer ที่ page นั้น | ล้อเมาส์ = เลื่อน"
        else:
            title = f" Sector Memory Matrix ({lay['cols']} Columns, 4KB / cell, {lay['count']:,} sectors) "
            tip = "💡 ดับเบิลคลิก sector เพื่อเปิด Hex Viewer (แดง = ไปที่ page แรกที่เสีย)"
        self.bitmap_canvas_frame.config(text=title)
        self.lbl_bitmap_tip.config(text=tip)
        self.update_bitmap_selected_label()

    # ---- label / selection -------------------------------------------------
    def bitmap_describe(self, idx):
        """ ข้อความอธิบายช่อง idx ตามโหมดปัจจุบัน """
        unit = BITMAP_LAYOUTS[self.bitmap_mode]["unit"]
        start = idx * unit
        end = start + unit - 1
        status = self.bitmap_status(idx)
        st = self.bitmap_status_text(status)
        if self.bitmap_mode == BITMAP_MODE_PAGE:
            sec = start // 4096
            extra = ""
            if status == "fail":
                extra = f" | {self.failed_page_err_counts.get(start, 0)} B mismatch"
            return f"Page {idx} (Sector {sec}) 0x{start:06X} - 0x{end:06X} | {st}{extra}"
        extra = ""
        if status == "fail":
            extra = f" ({self._bm_sector_fail_cnt.get(idx, 0)}/16 pages failed)"
        return f"Sector {idx} 0x{start:06X} - 0x{end:06X} | {st}{extra}"

    def update_bitmap_selected_label(self):
        unit = BITMAP_LAYOUTS[self.bitmap_mode]["unit"]
        idx = self.selected_bitmap_addr // unit
        self.lbl_bitmap_selected.config(text="Selected: " + self.bitmap_describe(idx))

    def select_bitmap_index(self, idx):
        """ เลือกช่อง: อัปเดตแค่ช่องเก่า/ใหม่ด้วย itemconfig แล้วตั้ง target กลาง """
        unit = BITMAP_LAYOUTS[self.bitmap_mode]["unit"]
        old = self._bm_sel_idx
        self._bm_sel_idx = idx
        self.selected_bitmap_addr = idx * unit
        if old is not None and old != idx:
            self._bm_apply_style(old, False)
        self._bm_apply_style(idx, True)
        self.set_active_target(self.selected_bitmap_addr, unit)
        self.update_bitmap_selected_label()

    def on_bitmap_click(self, event):
        idx = self.bitmap_hit(event)
        if idx is not None:
            self.select_bitmap_index(idx)

    def on_bitmap_double_click(self, event):
        self.on_bitmap_click(event)
        self.cmd_inspect_bitmap_selection()

    def on_bitmap_motion(self, event):
        idx = self.bitmap_hit(event)
        if idx is None:
            self.lbl_bitmap_hover.config(text="Hover: -")
        else:
            self.lbl_bitmap_hover.config(text="Hover: " + self.bitmap_describe(idx))

    def on_bitmap_wheel(self, event):
        step = -1 if event.delta > 0 else 1
        self.bitmap_canvas.yview_scroll(step * 3, "units")

    def on_bitmap_mode_changed(self, event=None):
        new_mode = BITMAP_MODE_PAGE if self.bitmap_mode_cb.current() == 1 else BITMAP_MODE_SECTOR
        if new_mode == self.bitmap_mode:
            return
        # คงตำแหน่งที่เลือกอยู่ (address เดียว) แล้วปัดลงตามหน่วยของโหมดใหม่
        self.bitmap_mode = new_mode
        self.render_bitmap_grid()
        self.set_active_target(self.selected_bitmap_addr, BITMAP_LAYOUTS[new_mode]["unit"])
        self.bitmap_scroll_to_selected()

    def bitmap_scroll_to_selected(self):
        lay = self.bitmap_layout()
        idx = self.selected_bitmap_addr // lay["unit"]
        y = self.bitmap_cell_xy(lay, idx)[1]
        self.root.update_idletasks()
        self.bitmap_canvas.yview_moveto(max(0.0, (y - 60) / float(lay["total_h"])))

    def cmd_inspect_bitmap_selection(self):
        if not self.check_jedec_requirement():
            return
        addr = self.selected_bitmap_addr
        if self.bitmap_mode == BITMAP_MODE_PAGE:
            self.goto_hex_viewer(addr & ~0xFF, 256)
            return
        # โหมด Sector: sector สีแดง -> page แรกที่เสียใน sector นั้น / อื่นๆ -> page แรกของ sector
        sec = addr // 4096
        fails = sorted(p for p in self.failed_pages if p // 4096 == sec)
        target = fails[0] if fails else sec * 4096
        self.goto_hex_viewer(target, 256)

    # =========================================================================
    # EXPORT FLASH BITMAP AS PNG IMAGE  (วาดใหม่ด้วย Pillow จากข้อมูลโดยตรง ไม่จับภาพ Canvas)
    # -------------------------------------------------------------------------
    # - Pillow ถูก import แบบ lazy เฉพาะตอนกดปุ่ม (ไม่ติดตั้งก็เปิดโปรแกรมได้)
    # - ข้อความในภาพเป็นภาษาอังกฤษ (ฟอนต์ที่หาได้ทั่วไปไม่รองรับภาษาไทย)
    # - ถ่ายสำเนาข้อมูล (snapshot) ก่อนวาด กันข้อมูลเปลี่ยนระหว่าง export
    # =========================================================================
    @staticmethod
    def _export_font(size, bold=False):
        from PIL import ImageFont
        if bold:
            names = ["consolab.ttf", "DejaVuSansMono-Bold.ttf", "arialbd.ttf"]
        else:
            names = ["consola.ttf", "DejaVuSansMono.ttf", "arial.ttf"]
        for n in names:
            try:
                return ImageFont.truetype(n, size)
            except OSError:
                continue
        try:
            return ImageFont.load_default(size)   # Pillow >= 10.1
        except TypeError:
            return ImageFont.load_default()

    @staticmethod
    def _text_w(draw, text, font):
        try:
            return int(draw.textlength(text, font=font))
        except Exception:
            return len(text) * 7

    @staticmethod
    def _heat_color(ratio):
        """ ไล่สีจากส้มอ่อน (เสียน้อย) -> แดงเข้ม (เสียมาก) """
        ratio = max(0.0, min(1.0, ratio))
        lo, hi = (255, 170, 130), (120, 0, 0)
        return tuple(int(lo[i] + (hi[i] - lo[i]) * ratio) for i in range(3))

    def snapshot_bitmap_for_export(self):
        return dict(
            mode=self.bitmap_mode,
            chip_size=self.chip_size,
            failed_pages=list(self.failed_pages),
            err_counts=dict(self.failed_page_err_counts),
            tested_sectors=set(self.tested_sectors),
            tested_pages=set(self.tested_pages),
            device=self.device_name or "(JEDEC ID not read)",
            jedec=self.jedec_id_str or "-- -- --",
            partial=self.result_partial,
            last_test=self.last_test_time,
            note=self.ent_bitmap_note.get().strip(),
            heatmap=bool(self.bitmap_heatmap_var.get()),
            exported=time.time(),
        )

    def build_bitmap_image(self, snap):
        """ คืน (PIL.Image, stats dict) """
        from PIL import Image, ImageDraw

        page_mode = (snap["mode"] == BITMAP_MODE_PAGE)
        unit = 256 if page_mode else 4096
        chip = snap["chip_size"]
        count = chip // unit
        if page_mode:
            cols, box, gap, group, group_gap = 64, 10, 2, 16, 4   # 16 คอลัมน์ = 1 sector -> เว้นช่องคั่น sector
        else:
            cols, box, gap, group, group_gap = 32, 22, 3, 32, 0
        cell = box + gap
        rows = -(-count // cols)
        label_every = 4 if page_mode else 1

        # ---- สถิติ / ความรุนแรงต่อช่อง ----
        failed = snap["failed_pages"]
        errs = snap["err_counts"]
        fail_sector_pages = {}
        for p in failed:
            fail_sector_pages[p // 4096] = fail_sector_pages.get(p // 4096, 0) + 1
        mismatch_total = sum(errs.values())
        defect_rate = mismatch_total / float(chip) * 100.0
        if page_mode:
            severity = {p // 256: errs.get(p, 0) / 256.0 for p in failed}
            tested = snap["tested_pages"]
        else:
            severity = {s: n / 16.0 for s, n in fail_sector_pages.items()}
            tested = snap["tested_sectors"]
        coverage = len(tested) * 100.0 / count if count else 0.0
        stats = dict(failed_pages=len(failed), impacted_sectors=len(fail_sector_pages),
                     mismatch_bytes=mismatch_total, defect_rate=defect_rate, coverage=coverage)

        def fmt_t(t):
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "n/a"

        mode_txt = "Page view (256 B / cell)" if page_mode else "Sector view (4 KB / cell)"
        ink, red, green, orange = "#222222", "#C0261C", "#1D8339", "#C25E00"
        lines = [
            (f"Device: {snap['device']}    JEDEC ID: {snap['jedec']}", ink),
            (f"Chip size: {self.fmt_size(chip)}    View: {mode_txt}    Exported: {fmt_t(snap['exported'])}", ink),
            (f"Last test: {fmt_t(snap['last_test'])}    Coverage: {coverage:.1f}% of cells tested", ink),
            (f"Failed pages: {len(failed):,} / {chip // 256:,}    Impacted sectors: {len(fail_sector_pages):,} / {chip // 4096:,}",
             red if failed else green),
            (f"Mismatch bytes: {mismatch_total:,}    Defect rate: {defect_rate:.4f} %", red if failed else green),
        ]
        if snap["partial"]:
            lines.append(("RESULT: PARTIAL - test was aborted / incomplete, data may not cover the whole chip", orange))
        note = snap["note"]
        if note:
            if len(note) > 90:
                note = note[:87] + "..."
            lines.append((f"Note: {note}", ink))

        # ---- ขนาดภาพ ----
        pad = 16
        margin_left = 100
        grid_w = cols * cell + ((cols - 1) // group) * group_gap
        W = max(margin_left + grid_w + 24, 860)
        title_h, line_h, legend_h, foot_h = 34, 20, 52, 30
        head_h = pad + title_h + line_h * len(lines) + 8
        grid_top = head_h + legend_h
        H = grid_top + rows * cell + 6 + foot_h

        img = Image.new("RGB", (W, H), "white")
        d = ImageDraw.Draw(img)
        f_title = self._export_font(20, True)
        f_text = self._export_font(13)
        f_small = self._export_font(11)
        f_lab = self._export_font(10 if page_mode else 11)

        d.text((pad, pad), f"Flash Bitmap - {'Page' if page_mode else 'Sector'} view", fill="#111111", font=f_title)
        y = pad + title_h
        for text, color in lines:
            d.text((pad, y), text, fill=color, font=f_text)
            y += line_h

        # ---- Legend ----
        C_PASS, C_FAIL, C_UNTEST = "#34C759", "#FF3B30", "#8E8E93"

        def mark_x(x1, y1, x2, y2):
            m = 2
            d.line((x1 + m, y1 + m, x2 - m, y2 - m), fill="white", width=1)
            d.line((x1 + m, y2 - m, x2 - m, y1 + m), fill="white", width=1)

        ly = head_h + 2
        x = pad
        d.rectangle((x, ly, x + 14, ly + 14), fill=C_PASS)
        d.text((x + 20, ly), "Pass (tested, no mismatch)", fill=ink, font=f_small)
        x += 20 + self._text_w(d, "Pass (tested, no mismatch)", f_small) + 24
        d.rectangle((x, ly, x + 14, ly + 14), fill=C_FAIL, outline="#7A0000")
        mark_x(x, ly, x + 14, ly + 14)
        d.text((x + 20, ly), "Fail (X mark)", fill=ink, font=f_small)
        x += 20 + self._text_w(d, "Fail (X mark)", f_small) + 24
        d.rectangle((x, ly, x + 14, ly + 14), fill=C_UNTEST)
        d.text((x + 20, ly), "Untested (NOT verified as pass)", fill=ink, font=f_small)

        ly2 = ly + 22
        if snap["heatmap"]:
            for i in range(90):
                d.line((pad + i, ly2, pad + i, ly2 + 12), fill=self._heat_color(i / 89.0))
            what = "mismatch bytes per page (1-256)" if page_mode else "failing pages per sector (1-16)"
            d.text((pad + 100, ly2), f"Heatmap: light = few, dark = many  ({what})", fill=ink, font=f_small)
        else:
            d.text((pad, ly2), "Fail cells use a single red; tick 'Heatmap' to colour by severity.", fill="#666666", font=f_small)

        # ---- Grid ----
        gx0 = margin_left
        gy0 = grid_top
        for idx in range(count):
            r, c = divmod(idx, cols)
            x1 = gx0 + c * cell + (c // group) * group_gap
            y1 = gy0 + r * cell
            x2, y2 = x1 + box - 1, y1 + box - 1
            if idx in severity:
                fill = self._heat_color(severity[idx]) if snap["heatmap"] else C_FAIL
                d.rectangle((x1, y1, x2, y2), fill=fill, outline="#7A0000")
                mark_x(x1, y1, x2, y2)
            elif idx in tested:
                d.rectangle((x1, y1, x2, y2), fill=C_PASS)
            else:
                d.rectangle((x1, y1, x2, y2), fill=C_UNTEST)

        # ---- ป้าย address ต้นแถว ----
        for r in range(0, rows, label_every):
            d.text((10, gy0 + r * cell - (1 if page_mode else 0)), f"0x{r * cols * unit:06X}", fill="#444444", font=f_lab)

        # ---- Footer ----
        foot = "Generated by SST25 / SST26 Tester & FA Programmer"
        if page_mode:
            foot += "  |  gaps between column groups = sector boundaries (16 pages); row label = start address of the row"
        else:
            foot += "  |  row label = start address of the row (32 sectors per row)"
        d.text((pad, H - foot_h + 8), foot, fill="#666666", font=f_small)
        return img, stats

    def cmd_export_bitmap_image(self):
        if not self.ensure_idle():
            return
        try:
            from PIL import PngImagePlugin
        except ImportError:
            messagebox.showerror("Pillow not installed",
                                 "ต้องติดตั้ง Pillow ก่อนจึงจะ Export รูปได้:\n\n    pip install pillow\n\nแล้วเปิดโปรแกรมใหม่ครับ")
            return

        if not self.tested_sectors and not self.failed_pages:
            if not messagebox.askyesno(
                    "No test data",
                    "ยังไม่มีผลการทดสอบ ภาพที่ได้จะเป็นสีเทา (Untested) ทั้งภาพ\nต้องการ Export ต่อหรือไม่?",
                    default="no"):
                return

        snap = self.snapshot_bitmap_for_export()   # ถ่ายสำเนาข้อมูลก่อนวาด
        mode_tag = "page" if snap["mode"] == BITMAP_MODE_PAGE else "sector"
        id_tag = snap["jedec"].replace(" ", "")
        if "-" in id_tag:
            id_tag = "chip"
        ts = time.strftime("%Y%m%d_%H%M%S")
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            initialfile=f"bitmap_{id_tag}_{mode_tag}_{ts}.png",
            filetypes=[("PNG image", "*.png"), ("All Files", "*.*")],
            title="Export Flash Bitmap as Image")
        if not path:
            return

        tmp = path + ".part"   # เขียนไฟล์ชั่วคราวก่อน กันได้ไฟล์ครึ่งๆ กลางๆ
        self.update_phase_status("[ Exporting image... ]")
        try:
            img, st = self.build_bitmap_image(snap)
            meta = PngImagePlugin.PngInfo()
            for k, v in (
                ("Title", f"Flash Bitmap ({mode_tag})"),
                ("Software", "SST25 / SST26 Tester & FA Programmer"),
                ("Device", snap["device"]),
                ("JEDEC_ID", snap["jedec"]),
                ("ChipSize", self.fmt_size(snap["chip_size"])),
                ("View", mode_tag),
                ("FailedPages", st["failed_pages"]),
                ("ImpactedSectors", st["impacted_sectors"]),
                ("MismatchBytes", st["mismatch_bytes"]),
                ("DefectRatePct", f"{st['defect_rate']:.4f}"),
                ("CoveragePct", f"{st['coverage']:.1f}"),
                ("Partial", "yes" if snap["partial"] else "no"),
                ("Exported", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(snap["exported"]))),
                ("Note", snap["note"]),
            ):
                try:
                    meta.add_text(k, str(v))
                except Exception:
                    pass
            img.save(tmp, format="PNG", pnginfo=meta)
            os.replace(tmp, path)
            self.ops_log(f"[SYSTEM] 🖼️ Bitmap image exported: {path} ({img.width}x{img.height}px, {mode_tag} view)")
            messagebox.showinfo("Export complete", f"บันทึกรูปแล้ว:\n{path}\n\nขนาด {img.width} x {img.height} px")
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            messagebox.showerror("Export failed", f"Export รูปไม่สำเร็จ: {e}")
        finally:
            self.update_phase_status("[ State: IDLE ]")

    # =========================================================================
    # TAB 4: DEDICATED HEX VIEWER
    # =========================================================================
    def setup_tab_hex(self):
        nav_frame = ttk.LabelFrame(self.tab_hex, text=" Memory Navigation & Range Controls ")
        nav_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(nav_frame, text="View Size:").grid(row=0, column=0, padx=5, pady=6, sticky="e")
        self.hex_view_size_cb = ttk.Combobox(nav_frame, width=18, state="readonly")
        self.hex_view_size_cb['values'] = ["Page (256 Bytes)", "Sector (4KB / 4096B)"]
        self.hex_view_size_cb.current(0)
        self.hex_view_size_cb.grid(row=0, column=1, padx=5, pady=6)
        self.hex_view_size_cb.bind("<<ComboboxSelected>>", self.on_hex_view_size_changed)

        ttk.Label(nav_frame, text="Address (Hex):").grid(row=0, column=2, padx=5, pady=6, sticky="e")
        self.ent_hex_jump = ttk.Entry(nav_frame, width=12)
        self.ent_hex_jump.insert(0, "0x000000")
        self.ent_hex_jump.grid(row=0, column=3, padx=5, pady=6)
        self.ent_hex_jump.bind("<KeyRelease>", self.on_hex_jump_input)

        self.lbl_hex_sec_page = ttk.Label(nav_frame, text="Sector: 0 (0-511)  |  Page: 0 (0-8191)", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_hex_sec_page.grid(row=0, column=4, padx=12, pady=6, sticky="w")

        ttk.Button(nav_frame, text="◀ Prev ", command=self.cmd_hex_prev_block).grid(row=0, column=5, padx=4, pady=6)
        ttk.Button(nav_frame, text="Next ▶", command=self.cmd_hex_next_block).grid(row=0, column=6, padx=4, pady=6)

        btn_load_hex = ttk.Button(nav_frame, text="📥 Load Hex Data", command=self.load_hex_view_page)
        btn_load_hex.grid(row=0, column=7, padx=6, pady=6)

        self.lbl_hex_page_info = ttk.Label(nav_frame, text="Range: 0x000000 - 0x0000FF", font=("Consolas", 9, "bold"))
        self.lbl_hex_page_info.grid(row=0, column=8, padx=10, pady=6)

        # แถวที่ 2: Dropdown เลือก page ที่เสีย (ข้าม sector ได้)
        self._fail_dd_pages = []
        self._fail_dd_by_sector = {}
        self._fail_dd_sectors = []
        self._fail_dd_cur_sector = None
        fail_nav = ttk.Frame(nav_frame)
        fail_nav.grid(row=1, column=0, columnspan=9, sticky="w", padx=5, pady=(0, 6))
        ttk.Label(fail_nav, text="Failing Sector:").pack(side="left", padx=4)
        self.fail_sector_cb = ttk.Combobox(fail_nav, width=22, state="readonly", font=("Consolas", 9))
        self.fail_sector_cb.pack(side="left", padx=4)
        self.fail_sector_cb.bind("<<ComboboxSelected>>", self.on_fail_sector_selected)
        ttk.Label(fail_nav, text="Page:").pack(side="left", padx=(8, 2))
        self.fail_page_cb = ttk.Combobox(fail_nav, width=34, state="readonly", font=("Consolas", 9))
        self.fail_page_cb.pack(side="left", padx=4)
        self.fail_page_cb.bind("<<ComboboxSelected>>", self.on_fail_page_selected)
        self.lbl_fail_nav = ttk.Label(fail_nav, text="Failing pages: 0", font=("Consolas", 9, "bold"), foreground="#666666")
        self.lbl_fail_nav.pack(side="left", padx=10)

        view_frame = ttk.LabelFrame(self.tab_hex, text=" Hex Data Memory Array ")
        view_frame.pack(fill="both", expand=True, padx=10, pady=5)

        self.txt_hex_display = scrolledtext.ScrolledText(view_frame, font=("Consolas", 10), state="disabled", bg="#1E1E1E", fg="#D4D4D4")
        self.txt_hex_display.pack(fill="both", expand=True, padx=5, pady=5)
        self.txt_hex_display.tag_config("mismatch", background="#FF3B30", foreground="#FFFFFF")

    def on_hex_jump_input(self, event=None):
        val = self.ent_hex_jump.get().strip()
        try:
            addr = int(val, 16)
            self.set_active_target(addr)
        except ValueError:
            pass

    def on_hex_view_size_changed(self, event=None):
        if "Sector" in self.hex_view_size_cb.get():
            self.bytes_per_hex_view = 4096
        else:
            self.bytes_per_hex_view = 256
        self.update_target_info_labels()

    def cmd_hex_prev_block(self):
        if self.target_hex_addr >= self.bytes_per_hex_view:
            self.set_active_target(self.target_hex_addr - self.bytes_per_hex_view)
            self.ent_hex_jump.delete(0, tk.END)
            self.ent_hex_jump.insert(0, f"0x{self.target_hex_addr:06X}")

    def cmd_hex_next_block(self):
        if self.target_hex_addr + self.bytes_per_hex_view < self.chip_size:
            self.set_active_target(self.target_hex_addr + self.bytes_per_hex_view)
            self.ent_hex_jump.delete(0, tk.END)
            self.ent_hex_jump.insert(0, f"0x{self.target_hex_addr:06X}")

    def refresh_fail_dropdown(self):
        """ สร้างรายการ Sector/Page ที่เสียใหม่ (เรียกหลังทดสอบเสร็จ / New Chip) """
        if not hasattr(self, 'fail_page_cb'):
            return
        pages = sorted(self.failed_pages)
        by_sec = {}
        for p in pages:
            by_sec.setdefault(p // 4096, []).append(p)
        self._fail_dd_pages = pages
        self._fail_dd_by_sector = by_sec
        self._fail_dd_sectors = sorted(by_sec)
        self._fail_dd_cur_sector = None
        self.fail_sector_cb['values'] = [f"Sector {s} ({len(by_sec[s])} pg)" for s in self._fail_dd_sectors]
        self.fail_sector_cb.set("")
        self.fail_page_cb['values'] = []
        self.fail_page_cb.set("")
        self.update_fail_nav_label()

    def fill_fail_page_cb(self, sec):
        """ ใส่รายการ page ที่เสียของ sector นั้น (สูงสุด 16 รายการ) """
        if self._fail_dd_cur_sector != sec:
            self._fail_dd_cur_sector = sec
            self.fail_page_cb['values'] = [
                f"Page {p // 256} | 0x{p:06X} | {self.failed_page_err_counts.get(p, 0)} B"
                for p in self._fail_dd_by_sector.get(sec, [])
            ]

    def update_fail_nav_label(self):
        """ sync dropdown ทั้งสองช่องกับ page ที่กำลังดูอยู่ """
        if not hasattr(self, 'lbl_fail_nav'):
            return
        pages = self._fail_dd_pages
        if not pages:
            self.fail_sector_cb.set("")
            self.fail_page_cb['values'] = []
            self.fail_page_cb.set("")
            self._fail_dd_cur_sector = None
            self.lbl_fail_nav.config(text="Failing pages: 0", foreground="#666666")
            return

        cur = self.target_hex_addr & ~0xFF
        sec = cur // 4096
        sec_pages = self._fail_dd_by_sector.get(sec)
        total = len(pages)

        if sec_pages:
            self.fail_sector_cb.current(self._fail_dd_sectors.index(sec))
            self.fill_fail_page_cb(sec)
            if cur in sec_pages:
                self.fail_page_cb.current(sec_pages.index(cur))
                gi = bisect.bisect_left(pages, cur)
                self.lbl_fail_nav.config(text=f"Failing page {gi + 1} / {total}", foreground="#FF3B30")
            else:
                self.fail_page_cb.set("")
                self.lbl_fail_nav.config(text=f"Failing pages: {total}", foreground="#FF3B30")
        else:
            self.fail_sector_cb.set("")
            self.fail_page_cb['values'] = []
            self.fail_page_cb.set("")
            self._fail_dd_cur_sector = None
            self.lbl_fail_nav.config(text=f"Failing pages: {total}", foreground="#FF3B30")

    def on_fail_sector_selected(self, event=None):
        """ เลือก sector -> กระโดดไป page แรกที่เสียของ sector นั้น """
        idx = self.fail_sector_cb.current()
        if 0 <= idx < len(self._fail_dd_sectors):
            sec = self._fail_dd_sectors[idx]
            self.goto_hex_viewer(self._fail_dd_by_sector[sec][0], 256)

    def on_fail_page_selected(self, event=None):
        sec = self._fail_dd_cur_sector
        idx = self.fail_page_cb.current()
        sec_pages = self._fail_dd_by_sector.get(sec, [])
        if 0 <= idx < len(sec_pages):
            self.goto_hex_viewer(sec_pages[idx], 256)

    def get_expected_byte(self, offset, pat_type, custom_hex_str="AA"):
        if pat_type == 0:
            return 0xFF
        elif pat_type == 1:
            return 0x00
        elif pat_type == 2:
            return 0xAA
        elif pat_type == 3:
            return 0x55
        elif pat_type == 4:
            try:
                return int(custom_hex_str, 16) & 0xFF
            except ValueError:
                return 0xAA
        elif pat_type == 5:
            hash_val = (offset ^ 0x5BF03635) & 0xFFFFFFFF
            hash_val = ((hash_val ^ (hash_val >> 16)) * 0x45d9f3b) & 0xFFFFFFFF
            hash_val = ((hash_val ^ (hash_val >> 16)) * 0x45d9f3b) & 0xFFFFFFFF
            return (hash_val ^ (hash_val >> 16)) & 0xFF
        elif pat_type == 6:
            return 0xAA if (offset % 2 == 0) else 0x55
        elif pat_type == 7:
            return offset & 0xFF
        return 0xFF

    def is_mismatch_byte(self, abs_addr, b):
        """ ไฮไลต์เฉพาะ address ที่อยู่ในช่วงที่ verify จริงเท่านั้น """
        if self.last_verified_pat_type is None or not self.last_verified_range:
            return False
        lo, hi = self.last_verified_range
        if not (lo <= abs_addr < hi):
            return False
        return b != self.get_expected_byte(abs_addr, self.last_verified_pat_type, self.last_verified_custom_hex)

    def load_hex_view_page(self):
        if not self.check_jedec_requirement():
            return
        try:
            addr = int(self.ent_hex_jump.get().strip(), 16)
            addr = addr & ~0xF
            if 0 <= addr and addr + self.bytes_per_hex_view <= self.chip_size:
                self.set_active_target(addr)
            else:
                messagebox.showerror("Error", f"Address/View size out of range (0x000000 - 0x{self.chip_size - 1:06X})")
                return
        except ValueError:
            messagebox.showerror("Error", "Invalid Hex Address format")
            return

        self.update_phase_status("[ Phase: LOADING HEX DATA... ]")
        addr_str = f"0x{self.target_hex_addr:06X}"
        resp = self.execute_cmd_with_progress(f"READ:{addr_str}:{self.bytes_per_hex_view}", ["DATA:"])
        if not resp or not resp.startswith("DATA:"):
            self.update_phase_status("[ State: IDLE ]")
            return

        raw_hex_list = resp[5:].strip().split()
        try:
            raw_bytes = bytes([int(x, 16) for x in raw_hex_list])
        except ValueError:
            self.ops_log("[ERROR] Hex data parse error (invalid DATA line)")
            self.update_phase_status("[ State: IDLE ]")
            return

        if len(raw_bytes) != self.bytes_per_hex_view:
            self.ops_log(f"[WARN] Expected {self.bytes_per_hex_view} bytes but received {len(raw_bytes)}")

        self.txt_hex_display.config(state="normal")
        self.txt_hex_display.delete('1.0', tk.END)

        header = "Offset    00 01 02 03 04 05 06 07  08 09 0A 0B 0C 0D 0E 0F  Decoded ASCII\n"
        header += "-" * 77 + "\n"
        self.txt_hex_display.insert(tk.END, header)

        for i in range(0, len(raw_bytes), 16):
            chunk = raw_bytes[i:i + 16]
            row_addr = f"{self.target_hex_addr + i:08X}"

            self.txt_hex_display.insert(tk.END, f"{row_addr}  ")

            for j in range(len(chunk)):
                b = chunk[j]
                abs_addr = self.target_hex_addr + i + j
                hex_str = f"{b:02X}"
                if self.is_mismatch_byte(abs_addr, b):
                    self.txt_hex_display.insert(tk.END, hex_str, "mismatch")
                else:
                    self.txt_hex_display.insert(tk.END, hex_str)

                if j == 7:
                    self.txt_hex_display.insert(tk.END, "  ")
                elif j < 15:
                    self.txt_hex_display.insert(tk.END, " ")

            if len(chunk) < 16:
                rem = 16 - len(chunk)
                pad_space = rem * 3 + (1 if len(chunk) <= 8 else 0)
                self.txt_hex_display.insert(tk.END, " " * pad_space)

            self.txt_hex_display.insert(tk.END, "  |")

            for j in range(len(chunk)):
                b = chunk[j]
                abs_addr = self.target_hex_addr + i + j
                char_str = chr(b) if 32 <= b <= 126 else "."
                if self.is_mismatch_byte(abs_addr, b):
                    self.txt_hex_display.insert(tk.END, char_str, "mismatch")
                else:
                    self.txt_hex_display.insert(tk.END, char_str)

            self.txt_hex_display.insert(tk.END, "|\n")

        self.txt_hex_display.config(state="disabled")
        self.update_phase_status("[ State: IDLE ]")

    # =========================================================================
    # TAB 5: DEDICATED TARGETED LOOP & STRESS TEST TAB
    # =========================================================================
    def setup_tab_loop(self):
        target_frame = ttk.LabelFrame(self.tab_loop, text=" 🎯 Central Active Target Context ")
        target_frame.pack(fill="x", padx=10, pady=5)

        t_row = ttk.Frame(target_frame)
        t_row.pack(fill="x", padx=6, pady=4)

        ttk.Label(t_row, text="Address (Hex):").grid(row=0, column=0, padx=4, pady=2, sticky="e")
        self.ent_loop_addr = ttk.Entry(t_row, width=12)
        self.ent_loop_addr.insert(0, "0x000000")
        self.ent_loop_addr.grid(row=0, column=1, padx=4, pady=2, sticky="w")
        self.ent_loop_addr.bind("<KeyRelease>", self.on_loop_addr_input)

        ttk.Label(t_row, text="Length:").grid(row=0, column=2, padx=4, pady=2, sticky="e")
        self.ent_loop_len = ttk.Entry(t_row, width=10)
        self.ent_loop_len.insert(0, "4096")
        self.ent_loop_len.grid(row=0, column=3, padx=4, pady=2, sticky="w")
        self.ent_loop_len.bind("<KeyRelease>", self.on_loop_len_input)

        self.lbl_loop_sec_page = ttk.Label(t_row, text="Sector: 0 (0-511)  |  Page: 0 (0-8191)", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_loop_sec_page.grid(row=0, column=4, padx=12, pady=2, sticky="w")

        self.lbl_target_summary = ttk.Label(target_frame, text="🎯 ACTIVE TARGET: Range 0x000000 - 0x000FFF (4096 Bytes)", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_target_summary.pack(anchor="w", padx=10, pady=(2, 6))

        cfg_frame = ttk.LabelFrame(self.tab_loop, text=" ⚙️ Loop Execution Parameters & Stress Options ")
        cfg_frame.pack(fill="x", padx=10, pady=5)

        c_row1 = ttk.Frame(cfg_frame)
        c_row1.pack(fill="x", padx=6, pady=4)

        ttk.Label(c_row1, text="Stress Operation:").grid(row=0, column=0, padx=4, pady=2, sticky="e")
        self.loop_op_cb = ttk.Combobox(c_row1, width=22, state="readonly")
        self.loop_op_cb['values'] = [
            "🔍 Verify Pattern",
            "✍️ Write Pattern",
            "🔄 Erase -> Write -> Verify"
        ]
        self.loop_op_cb.current(0)
        self.loop_op_cb.grid(row=0, column=1, padx=4, pady=2, sticky="w")

        ttk.Label(c_row1, text="Pattern Type:").grid(row=0, column=2, padx=4, pady=2, sticky="e")
        self.loop_pat_cb = ttk.Combobox(c_row1, width=20, state="readonly")
        self.loop_pat_cb['values'] = [
            "0: All 0xFF",
            "1: All 0x00",
            "2: All 0xAA",
            "3: All 0x55",
            "4: Custom Hex",
            "5: Pseudo-Random",
            "6: Alt 0xAA/0x55",
            "7: Inc (0x00-0xFF)"
        ]
        self.loop_pat_cb.current(2)
        self.loop_pat_cb.grid(row=0, column=3, padx=4, pady=2, sticky="w")

        ttk.Label(c_row1, text="Custom Hex (0x):").grid(row=0, column=4, padx=4, pady=2, sticky="e")
        self.ent_loop_custom_hex = ttk.Entry(c_row1, width=6)
        self.ent_loop_custom_hex.insert(0, "AA")
        self.ent_loop_custom_hex.grid(row=0, column=5, padx=4, pady=2, sticky="w")

        c_row2 = ttk.Frame(cfg_frame)
        c_row2.pack(fill="x", padx=6, pady=4)

        ttk.Label(c_row2, text="Loop Mode:").pack(side="left", padx=4)
        self.loop_mode_var = tk.StringVar(value="CONTINUOUS")

        rb_cont = ttk.Radiobutton(c_row2, text="Continuous (วนไม่จำกัด)", value="CONTINUOUS", variable=self.loop_mode_var, command=self.on_loop_mode_radio_changed)
        rb_cont.pack(side="left", padx=4)

        rb_count = ttk.Radiobutton(c_row2, text="Fixed Count (กำหนดรอบ):", value="COUNT", variable=self.loop_mode_var, command=self.on_loop_mode_radio_changed)
        rb_count.pack(side="left", padx=4)

        self.ent_loop_max_count = ttk.Entry(c_row2, width=8, state="disabled")
        self.ent_loop_max_count.insert(0, "1000")
        self.ent_loop_max_count.pack(side="left", padx=2)

        ttk.Label(c_row2, text="Interval Delay (ms):").pack(side="left", padx=(12, 2))
        self.ent_loop_delay = ttk.Entry(c_row2, width=6)
        self.ent_loop_delay.insert(0, "50")
        self.ent_loop_delay.pack(side="left", padx=2)

        self.stop_on_fail_var = tk.BooleanVar(value=True)
        chk_stop_fail = ttk.Checkbutton(c_row2, text="🛑 Stop Immediately on First Failure", variable=self.stop_on_fail_var)
        chk_stop_fail.pack(side="left", padx=(16, 4))

        stat_frame = ttk.LabelFrame(self.tab_loop, text=" 📊 Real-time Stress Test Statistics ")
        stat_frame.pack(fill="x", padx=10, pady=5)

        s_grid = ttk.Frame(stat_frame)
        s_grid.pack(fill="x", padx=10, pady=6)

        ttk.Label(s_grid, text="Current Loop Iteration:").grid(row=0, column=0, sticky="e", padx=4)
        self.lbl_stat_iter = ttk.Label(s_grid, text="0 / ∞", font=("Consolas", 11, "bold"), foreground="#007ACC")
        self.lbl_stat_iter.grid(row=0, column=1, sticky="w", padx=4)

        ttk.Label(s_grid, text="Passed Cycles:").grid(row=0, column=2, sticky="e", padx=4)
        self.lbl_stat_pass = ttk.Label(s_grid, text="0", font=("Consolas", 11, "bold"), foreground="#34C759")
        self.lbl_stat_pass.grid(row=0, column=3, sticky="w", padx=4)

        ttk.Label(s_grid, text="Failed Cycles:").grid(row=0, column=4, sticky="e", padx=4)
        self.lbl_stat_fail = ttk.Label(s_grid, text="0", font=("Consolas", 11, "bold"), foreground="#FF3B30")
        self.lbl_stat_fail.grid(row=0, column=5, sticky="w", padx=4)

        act_row = ttk.Frame(self.tab_loop)
        act_row.pack(fill="x", padx=10, pady=4)

        self.btn_run_loop = ttk.Button(act_row, text="▶ START TARGET LOOP", command=self.cmd_start_target_loop)
        self.btn_run_loop.pack(side="left", padx=4)

        self.btn_stop_loop = ttk.Button(act_row, text="⛔ STOP LOOP", command=self.cmd_stop)
        self.btn_stop_loop.pack(side="left", padx=4)

        btn_reset_stats = ttk.Button(act_row, text="🔄 Reset Statistics", command=self.reset_loop_stats)
        btn_reset_stats.pack(side="left", padx=4)

        btn_clear_loop_log = ttk.Button(act_row, text="🧹 Clear Event Log", command=self.cmd_clear_loop_log)
        btn_clear_loop_log.pack(side="right", padx=4)

        log_frame = ttk.LabelFrame(self.tab_loop, text=" 📜 Loop Event & Error Log History ")
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)

        self.txt_loop_log = scrolledtext.ScrolledText(log_frame, font=("Consolas", 9), state="disabled", bg="#1E1E1E", fg="#D4D4D4")
        self.txt_loop_log.pack(fill="both", expand=True, padx=5, pady=5)

    def sync_target_to_loop_ui(self):
        self.ent_loop_addr.delete(0, tk.END)
        self.ent_loop_addr.insert(0, f"0x{self.target_hex_addr:06X}")
        self.ent_loop_len.delete(0, tk.END)
        self.ent_loop_len.insert(0, str(self.target_len))
        self.update_target_info_labels()

    def on_loop_addr_input(self, event=None):
        val = self.ent_loop_addr.get().strip()
        try:
            addr = int(val, 16)
            self.set_active_target(addr)
        except ValueError:
            pass

    def on_loop_len_input(self, event=None):
        val = self.ent_loop_len.get().strip()
        if val.isdigit():
            self.target_len = int(val)
            self.update_target_info_labels()

    def on_loop_mode_radio_changed(self):
        if self.loop_mode_var.get() == "COUNT":
            self.ent_loop_max_count.config(state="normal")
        else:
            self.ent_loop_max_count.config(state="disabled")

    def loop_log(self, text):
        if self.closing:  # กัน TclError หลังปิดหน้าต่าง
            return
        try:
            self.txt_loop_log.config(state="normal")
            self.txt_loop_log.insert(tk.END, text + "\n")
            self.txt_loop_log.see(tk.END)
            self.txt_loop_log.config(state="disabled")
        except tk.TclError:
            pass

    def cmd_clear_loop_log(self):
        self.txt_loop_log.config(state="normal")
        self.txt_loop_log.delete('1.0', tk.END)
        self.txt_loop_log.config(state="disabled")

    def reset_loop_stats(self):
        self.loop_pass_cnt = 0
        self.loop_fail_cnt = 0
        self.loop_current_iter = 0
        self.lbl_stat_iter.config(text="0 / ∞")
        self.lbl_stat_pass.config(text="0")
        self.lbl_stat_fail.config(text="0")

    def loop_sleep(self, delay_ms):
        """ หน่วงแบบไม่ทำให้ UI ค้าง และกด STOP ติดระหว่างรอ """
        end = time.time() + delay_ms / 1000.0
        while time.time() < end and self.loop_running and not self.closing:
            self.root.update()
            time.sleep(0.01)

    def cmd_start_target_loop(self):
        if self.loop_running:  # กันกด START ซ้อน
            return
        if not self.check_jedec_requirement():
            return
        if not self.is_connected():
            messagebox.showwarning("Warning", "Please connect to COM Port first!")
            return

        op_mode = self.loop_op_cb.get()

        # อ่าน + validate จากช่องกรอก (ไม่ clamp เงียบๆ)
        if not self.read_target_entries(self.ent_loop_addr, self.ent_loop_len):
            return
        if ("Write" in op_mode or "Erase" in op_mode) and not self.check_unlocked():
            return

        pat_idx = int(self.loop_pat_cb.get().split(":")[0])
        custom_hex = self.normalize_hex_byte(self.ent_loop_custom_hex.get(), "AA")
        addr_str = f"0x{self.target_hex_addr:06X}"
        len_str = str(self.target_len)
        delay_ms = int(self.ent_loop_delay.get().strip()) if self.ent_loop_delay.get().strip().isdigit() else 50

        is_fixed_count = (self.loop_mode_var.get() == "COUNT")
        max_count = int(self.ent_loop_max_count.get().strip()) if is_fixed_count and self.ent_loop_max_count.get().strip().isdigit() else 1000
        stop_on_fail = self.stop_on_fail_var.get()

        t_addr = self.target_hex_addr
        t_len = self.target_len
        first_sec = t_addr // 4096
        last_sec = (t_addr + t_len - 1) // 4096
        does_verify = "Verify" in op_mode

        self.stop_requested = False
        self.loop_running = True
        self.reset_loop_stats()

        # เริ่ม loop ใหม่ -> ล้างผล FA เก่า ไม่ให้ปนกัน
        if does_verify:
            self.clear_fa_data()
            self.clear_verified()

        self.loop_log("==========================================")
        self.loop_log("🚀 STARTING TARGETED STRESS LOOP ENGINE")
        self.loop_log(f"   Active Target: Addr {addr_str} | Len {len_str} Bytes")
        self.loop_log(f"   Op Mode: {op_mode} | Pattern #{pat_idx} (0x{custom_hex})")
        if "Write" in op_mode and "Erase" not in op_mode:
            self.loop_log("   ⚠️ Write Pattern ไม่ได้ Erase ก่อน — flash เปลี่ยน 1→0 ได้อย่างเดียว ผลอาจเพี้ยนถ้ายังไม่ได้ลบ")
        self.loop_log("==========================================")

        try:
            while self.loop_running and not self.closing:
                self.loop_current_iter += 1
                max_str = str(max_count) if is_fixed_count else "∞"
                self.lbl_stat_iter.config(text=f"{self.loop_current_iter} / {max_str}")
                self.update_phase_status(f"[ Loop #{self.loop_current_iter}/{max_str} ]")

                is_pass = False
                fail_reason = ""

                if "Verify Pattern" in op_mode:
                    self.set_verified(pat_idx, custom_hex, t_addr, t_len)
                    resp = self.execute_cmd_with_progress(f"VERIFY:{addr_str}:{len_str}:{pat_idx}:{custom_hex}", ["VERIFY:OK", "VERIFY:FAIL:"])
                    if resp == "VERIFY:OK":
                        is_pass = True
                        self.mark_tested(t_addr, t_len)
                    elif resp and resp.startswith("VERIFY:FAIL:"):
                        self.mark_tested(t_addr, t_len)
                        cnt, where = self.parse_verify_fail(resp)
                        fail_reason = f"VERIFY FAIL ({cnt} errors) @ {where}"
                    else:
                        fail_reason = "no valid response (timeout/abort/error)"

                elif "Write Pattern" in op_mode:
                    self.clear_verified()
                    resp = self.execute_cmd_with_progress(f"WRITE_PAT:{addr_str}:{len_str}:{pat_idx}:{custom_hex}", ["WRITE_PAT:OK"])
                    if resp == "WRITE_PAT:OK":
                        is_pass = True
                    else:
                        fail_reason = "WRITE failed (no valid response)"

                elif "Erase -> Write -> Verify" in op_mode:
                    # ลบให้ครบทุก sector ที่ target คร่อมอยู่
                    erase_ok = True
                    for s in range(first_sec, last_sec + 1):
                        if not self.loop_running:
                            erase_ok = False
                            break
                        r = self.execute_cmd_with_progress(f"ERASE:0x{s * 4096:06X}", ["ERASE:OK"])
                        # firmware ตอบ "ERASE:OK:0xADDR" -> ต้องใช้ startswith
                        if not (r and r.startswith("ERASE:OK")):
                            erase_ok = False
                            fail_reason = f"ERASE failed @ sector {s}"
                            break
                    if erase_ok:
                        self.clear_verified()
                        resp_write = self.execute_cmd_with_progress(f"WRITE_PAT:{addr_str}:{len_str}:{pat_idx}:{custom_hex}", ["WRITE_PAT:OK"])
                        if resp_write == "WRITE_PAT:OK":
                            self.set_verified(pat_idx, custom_hex, t_addr, t_len)
                            resp_ver = self.execute_cmd_with_progress(f"VERIFY:{addr_str}:{len_str}:{pat_idx}:{custom_hex}", ["VERIFY:OK", "VERIFY:FAIL:"])
                            if resp_ver == "VERIFY:OK":
                                is_pass = True
                                self.mark_tested(t_addr, t_len)
                            elif resp_ver and resp_ver.startswith("VERIFY:FAIL:"):
                                self.mark_tested(t_addr, t_len)
                                cnt, where = self.parse_verify_fail(resp_ver)
                                fail_reason = f"ERASE-WRITE-VERIFY FAIL ({cnt} errors) @ {where}"
                            else:
                                fail_reason = "VERIFY no valid response (timeout/abort/error)"
                        else:
                            fail_reason = "WRITE failed (no valid response)"

                if self.closing:
                    break

                # สาย USB หลุด -> หยุดทันที (ไม่วนต่อ ไม่นับเป็น fail)
                if not self.is_connected():
                    self.loop_log(f"🔌 [STOPPED] Serial disconnected during Loop #{self.loop_current_iter}")
                    break

                # ผู้ใช้กด STOP -> ไม่นับเป็น Fail
                if not self.loop_running:
                    self.loop_log(f"⛔ [STOPPED] Loop #{self.loop_current_iter} aborted by user")
                    break

                if is_pass:
                    self.loop_pass_cnt += 1
                    self.lbl_stat_pass.config(text=str(self.loop_pass_cnt))
                    if self.loop_current_iter % 10 == 0 or self.loop_current_iter == 1:
                        self.loop_log(f"🟢 Loop #{self.loop_current_iter}: PASSED")
                else:
                    self.loop_fail_cnt += 1
                    self.lbl_stat_fail.config(text=str(self.loop_fail_cnt))
                    self.loop_log(f"❌ Loop #{self.loop_current_iter}: {fail_reason}")
                    if stop_on_fail:
                        self.loop_log(f"🛑 [STOPPED] Loop terminated on first failure @ Loop #{self.loop_current_iter}")
                        break

                if is_fixed_count and self.loop_current_iter >= max_count:
                    self.loop_log(f"✅ Target Loop count of {max_count} iterations completed!")
                    break

                if delay_ms > 0:
                    self.loop_sleep(delay_ms)
        finally:
            self.loop_running = False
            if not self.closing:
                self.update_progress(0)
                self.update_phase_status("[ State: IDLE ]")
                # ส่งผลไปแท็บ FA / Bitmap
                if does_verify:
                    self.update_fa_table_data()
                    self.render_bitmap_grid()
                    if self.failed_pages:
                        self.notebook.select(self.tab_fa)

    # =========================================================================
    # TAB 6: IMPORT / EXPORT  (Intel HEX: Program / Compare / Export)
    # -------------------------------------------------------------------------
    # คำสั่ง firmware ที่ใช้:
    #   ERASE:0xADDR                   -> ERASE:OK:0xADDR
    #   WRITE_DATA:0xADDR:<HEX>        -> WRITE_DATA:OK
    #   READ:0xADDR:LEN                -> DATA:<hex bytes>
    # =========================================================================
    def setup_tab_io(self):
        file_frame = ttk.LabelFrame(self.tab_io, text=" 📁 Intel HEX File (.hex) ")
        file_frame.pack(fill="x", padx=10, pady=5)
        self.ent_io_file = ttk.Entry(file_frame, width=84)
        self.ent_io_file.pack(side="left", padx=6, pady=6)
        ttk.Button(file_frame, text="Browse...", command=self.cmd_io_browse).pack(side="left", padx=4, pady=6)
        ttk.Button(file_frame, text="🔎 Check File", command=self.cmd_io_load).pack(side="left", padx=4, pady=6)

        imp_frame = ttk.LabelFrame(self.tab_io, text=" 📥 Import: File → Chip  /  ⚖️ Compare ")
        imp_frame.pack(fill="x", padx=10, pady=5)
        i1 = ttk.Frame(imp_frame)
        i1.pack(fill="x", padx=6, pady=(6, 2))

        self.var_io_erase = tk.BooleanVar(value=True)
        self.var_io_verify = tk.BooleanVar(value=True)
        ttk.Checkbutton(i1, text="Erase affected sectors first", variable=self.var_io_erase).pack(side="left", padx=6)
        ttk.Checkbutton(i1, text="Verify after programming", variable=self.var_io_verify).pack(side="left", padx=6)

        i2 = ttk.Frame(imp_frame)
        i2.pack(fill="x", padx=6, pady=(2, 4))
        ttk.Button(i2, text="⚡ Program File → Chip", command=self.cmd_io_program).pack(side="left", padx=4)
        ttk.Button(i2, text="⚖️ Compare File vs Chip", command=self.cmd_io_compare).pack(side="left", padx=4)

        ttk.Label(imp_frame,
                  text="💡 Program / Compare ใช้ address ตามที่ระบุในไฟล์ .hex  |  Erase ลบทั้ง sector (4KB) ที่ไฟล์ครอบคลุม",
                  font=("Segoe UI", 8, "italic"), foreground="#666666").pack(anchor="w", padx=10, pady=(0, 4))

        exp_frame = ttk.LabelFrame(self.tab_io, text=" 📤 Export: Chip → .hex ")
        exp_frame.pack(fill="x", padx=10, pady=5)
        r1 = ttk.Frame(exp_frame)
        r1.pack(fill="x", padx=6, pady=4)

        ttk.Label(r1, text="Address (Hex):").pack(side="left", padx=4)
        self.ent_io_addr = ttk.Entry(r1, width=12)
        self.ent_io_addr.insert(0, "0x000000")
        self.ent_io_addr.pack(side="left", padx=4)
        self.ent_io_addr.bind("<KeyRelease>", self.on_io_addr_input)

        ttk.Label(r1, text="Length (Bytes):").pack(side="left", padx=(12, 4))
        self.ent_io_len = ttk.Entry(r1, width=12)
        self.ent_io_len.insert(0, "4096")
        self.ent_io_len.pack(side="left", padx=4)
        self.ent_io_len.bind("<KeyRelease>", self.on_io_len_input)

        self.btn_io_full = ttk.Button(r1, text=f"Full Chip ({self.chip_label})", command=self.cmd_io_full_chip)
        self.btn_io_full.pack(side="left", padx=8)

        self.lbl_io_sec_page = ttk.Label(r1, text="Sector: 0 (0-511)  |  Page: 0 (0-8191)", font=("Consolas", 9, "bold"), foreground="#007ACC")
        self.lbl_io_sec_page.pack(side="left", padx=10)

        r2 = ttk.Frame(exp_frame)
        r2.pack(fill="x", padx=6, pady=(2, 6))
        ttk.Button(r2, text="📤 Export Chip → .hex", command=self.cmd_io_export).pack(side="left", padx=4)
        self.var_io_skipff = tk.BooleanVar(value=False)
        ttk.Checkbutton(r2, text="Skip all-0xFF records (smaller file)", variable=self.var_io_skipff).pack(side="left", padx=10)
        ttk.Button(r2, text="🧹 Clear Log", command=self.cmd_io_clear_log).pack(side="right", padx=4)

        log_frame = ttk.LabelFrame(self.tab_io, text=" 📜 Import / Export Log ")
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)
        self.txt_io_log = scrolledtext.ScrolledText(log_frame, font=("Consolas", 9), state="disabled")
        self.txt_io_log.pack(fill="both", expand=True, padx=5, pady=5)

    # ---- UI helpers --------------------------------------------------------
    def io_log(self, text):
        if self.closing:
            return
        try:
            self.txt_io_log.config(state="normal")
            self.txt_io_log.insert(tk.END, text + "\n")
            self.txt_io_log.see(tk.END)
            self.txt_io_log.config(state="disabled")
        except tk.TclError:
            pass

    def cmd_io_clear_log(self):
        self.txt_io_log.config(state="normal")
        self.txt_io_log.delete('1.0', tk.END)
        self.txt_io_log.config(state="disabled")

    def cmd_io_browse(self):
        path = filedialog.askopenfilename(
            title="Select Intel HEX file",
            filetypes=[("Intel HEX", "*.hex *.ihex *.ihx"), ("All Files", "*.*")])
        if path:
            self.ent_io_file.delete(0, tk.END)
            self.ent_io_file.insert(0, path)
            self.cmd_io_load()

    def sync_target_to_io_ui(self):
        self.ent_io_addr.delete(0, tk.END)
        self.ent_io_addr.insert(0, f"0x{self.target_hex_addr:06X}")
        self.ent_io_len.delete(0, tk.END)
        self.ent_io_len.insert(0, str(self.target_len))
        self.update_target_info_labels()

    def on_io_addr_input(self, event=None):
        try:
            self.set_active_target(int(self.ent_io_addr.get().strip(), 16))
        except ValueError:
            pass

    def on_io_len_input(self, event=None):
        val = self.ent_io_len.get().strip()
        if val.isdigit():
            self.target_len = int(val)
            self.update_target_info_labels()

    def cmd_io_full_chip(self):
        self.set_active_target(0, self.chip_size)
        self.sync_target_to_io_ui()

    # ---- Intel HEX file loading -------------------------------------------
    def load_hex_file(self, path, check_range=True):
        """ อ่านไฟล์ .hex -> list ของ (addr, bytearray) หรือ None ถ้าผิดพลาด (แจ้งผู้ใช้แล้ว) """
        if not path:
            messagebox.showerror("Error", "กรุณาเลือกไฟล์ .hex ก่อน")
            return None
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except OSError as e:
            messagebox.showerror("Error", f"อ่านไฟล์ไม่ได้: {e}")
            return None
        try:
            segs = parse_intel_hex(text)
        except ValueError as e:
            self.io_log(f"❌ HEX parse error: {e}")
            messagebox.showerror("Intel HEX Error", str(e))
            return None
        if not segs:
            messagebox.showerror("Error", "ไฟล์นี้ไม่มีข้อมูล (ไม่มี data record)")
            return None
        hi = segs[-1][0] + len(segs[-1][1])
        if check_range and hi > self.chip_size:
            messagebox.showerror("Error", f"ไฟล์มีข้อมูลถึง 0x{hi - 1:06X} เกินขนาด chip ({self.chip_label})")
            return None
        return segs

    def io_describe_segments(self, segs):
        total = sum(len(d) for _, d in segs)
        last_a, last_d = segs[-1]
        self.io_log(f"   {len(segs)} segment(s) | {total:,} bytes | 0x{segs[0][0]:06X} - 0x{last_a + len(last_d) - 1:06X}")
        for a, d in segs[:8]:
            self.io_log(f"   • 0x{a:06X} - 0x{a + len(d) - 1:06X} ({len(d):,} B)")
        if len(segs) > 8:
            self.io_log(f"   ... (+{len(segs) - 8} more segments)")

    def cmd_io_load(self):
        """ ตรวจไฟล์ (parse + checksum) แล้วสรุปให้ดู ไม่ยุ่งกับชิป """
        path = self.ent_io_file.get().strip()
        segs = self.load_hex_file(path, check_range=False)
        if not segs:
            return
        self.io_log("=" * 42)
        self.io_log(f"🔎 {os.path.basename(path)} — checksum OK")
        self.io_describe_segments(segs)
        hi = segs[-1][0] + len(segs[-1][1])
        if hi > self.chip_size:
            self.io_log(f"⚠️ ไฟล์มีข้อมูลถึง 0x{hi - 1:06X} เกินขนาด chip ปัจจุบัน ({self.chip_label}) — ยังไม่ได้ Read JEDEC ID หรือไฟล์ใหญ่เกินชิป")

    # ---- job control -------------------------------------------------------
    def io_begin(self):
        self.job_running = True
        self.stop_requested = False
        self.update_progress(0)

    def io_end(self):
        self.job_running = False
        if not self.closing:
            self.update_progress(0)
            self.update_phase_status("[ State: IDLE ]")

    def io_should_stop(self):
        """ เรียกระหว่าง chunk: ให้ UI ตอบสนอง (กด STOP ได้) แล้วเช็กว่าควรเลิกหรือไม่ """
        now = time.time()
        if now - getattr(self, "_io_last_upd", 0.0) >= 0.03:   # อัปเดต UI ไม่เกิน ~30 ครั้ง/วินาที
            self._io_last_upd = now
            try:
                self.root.update()
            except tk.TclError:
                return True
        return self.stop_requested or self.closing or not self.is_connected()

    def io_fail(self, msg):
        """ แยก 'ผู้ใช้กด STOP' / 'สายหลุด' / 'error จริง' -> (state, message) """
        if not self.is_connected():
            return "error", "serial disconnected"
        if self.stop_requested:
            return "aborted", ""
        return "error", msg

    def io_interrupted(self):
        """ คืน (state, err) ถ้าควรเลิกทำต่อ มิฉะนั้นคืน None """
        if self.io_should_stop():
            return self.io_fail("stopped")
        return None

    @staticmethod
    def fmt_eta(sec):
        sec = int(max(0, sec))
        return f"{sec // 60}:{sec % 60:02d}"

    def io_progress(self, name, done, total, t0):
        pct = int(done * 100 / total) if total else 100
        now = time.time()
        if done < total and now - getattr(self, "_io_last_ui", 0.0) < 0.1:
            return   # ลดงานวาด UI: อัปเดตไม่เกิน 10 ครั้ง/วินาที
        self._io_last_ui = now
        elapsed = time.time() - t0
        eta = elapsed * (total - done) / done if done else 0
        self.update_progress(pct)
        self.update_phase_status(f"[ {name} {pct}% | ETA {self.fmt_eta(eta)} ]")

    # ---- low-level flash access -------------------------------------------
    def check_firmware_version(self):
        """ ถามเวอร์ชัน/ความสามารถของ firmware (เรียกหลัง Read JEDEC ID สำเร็จ) """
        self.fw_caps = set()
        resp = self.execute_cmd_with_progress("VERSION", ["VERSION:"], timeout=3.0, show_progress=False)
        if resp and resp.startswith("VERSION:"):
            parts = resp.split(":")
            self.fw_version = parts[1] if len(parts) > 1 else "?"
            self.fw_caps = set(c for c in (parts[2].split(",") if len(parts) > 2 else []) if c)
            self.ops_log(f"[SYSTEM] Firmware v{self.fw_version} | features: {', '.join(sorted(self.fw_caps)) or '-'}")
            return True
        if self.is_connected():
            self.ops_log("[WARN] Firmware เก่า (ไม่มีคำสั่ง VERSION) — Import/Export จะไม่ทำงาน ต้องแฟลช firmware v3")
            messagebox.showwarning("Firmware เก่า",
                                   "firmware บนบอร์ดเป็นเวอร์ชันเก่า (ไม่มี CRC / READ_BIN / WRITE_BIN)\n"
                                   "แท็บ Import / Export จะใช้ไม่ได้ กรุณาแฟลช firmware v3 แล้วกด Read JEDEC ID อีกครั้ง")
        return False

    def need_caps(self, *caps):
        miss = [c for c in caps if c not in self.fw_caps]
        if miss:
            messagebox.showerror("Firmware ไม่รองรับ",
                                 f"firmware บนบอร์ดยังไม่มีคำสั่ง: {', '.join(miss)}\n"
                                 "กรุณาแฟลช firmware v3 แล้วกด Read JEDEC ID อีกครั้ง")
            return False
        return True

    def io_read_block(self, addr, length):
        """ อ่านแบบ binary (READ_BIN) เร็วกว่า hex text ~3 เท่า  ต้องใช้ firmware ที่มีคำสั่ง READ_BIN """
        if self.busy or not self.is_connected():
            return None
        self.busy = True
        ser = self.ser
        old = ser.timeout
        try:
            ser.reset_input_buffer()
            ser.write(f"READ_BIN:0x{addr:06X}:{length}\n".encode())
            ser.timeout = 3
            head = ser.readline().decode(errors="ignore").strip()
            if head != f"BIN:{length}":
                if head:
                    self.io_log(f"[FIRMWARE] {head}")
                return None
            data = ser.read(length)
            return data if len(data) == length else None
        except Exception as e:
            self.handle_disconnect(e)
            return None
        finally:
            self.busy = False
            try:
                ser.timeout = old
            except Exception:
                pass

    @staticmethod
    def io_iter_runs(base, data, skip_ff):
        """ แบ่งข้อมูลเป็น "run" ต่อเนื่อง (<= IO_WRITE_CHUNK) โดยข้าม page (256B) ที่เป็น 0xFF ล้วนถ้า skip_ff
            yield (addr, bytes, scanned) — scanned = จำนวนไบต์ของ segment ที่สแกนผ่านแล้ว (ไว้ทำ progress) """
        cur_a = 0
        cur = None
        pos = 0
        n = len(data)
        while pos < n:
            a = base + pos
            end = min(n, pos + 256 - (a & 0xFF))
            piece = bytes(data[pos:end])
            before = pos
            pos = end
            if skip_ff and piece.count(0xFF) == len(piece):
                if cur is not None:
                    yield cur_a, bytes(cur), before
                    cur = None
                continue
            if cur is not None and cur_a + len(cur) == a and len(cur) + len(piece) <= IO_WRITE_CHUNK:
                cur.extend(piece)
            else:
                if cur is not None:
                    yield cur_a, bytes(cur), before
                cur_a = a
                cur = bytearray(piece)
        if cur is not None:
            yield cur_a, bytes(cur), n

    def io_write_segments(self, segs, skip_ff, total):
        """ เขียน segs ลงชิปด้วย WRITE_BIN แบบ pipeline (ส่งค้างได้ IO_WINDOW chunk ไม่ต้องรอ ack ทีละก้อน)
            คืน (state, err, sent_bytes)  state = ok | aborted | error """
        if self.busy or not self.is_connected():
            return "error", "serial busy / disconnected", 0
        self.busy = True
        ser = self.ser
        old_timeout = ser.timeout
        buf = bytearray()
        st = {"inflight": 0, "state": "ok", "err": "", "last": time.time()}
        sent = 0
        t0 = time.time()

        def pump():
            line = self.read_line(ser, buf)
            if not line:
                return
            if line == "WRITE_BIN:OK":
                st["inflight"] = max(0, st["inflight"] - 1)
                st["last"] = time.time()
            elif line.startswith("ERR:"):
                st["inflight"] = max(0, st["inflight"] - 1)
                if st["state"] == "ok":
                    st["state"], st["err"] = "error", f"firmware {line}"
                self.io_log(f"[FIRMWARE ERROR] {line}")

        try:
            ser.reset_input_buffer()
            ser.timeout = 0.005
            done_base = 0
            for base, data in segs:
                for addr, run, scanned in self.io_iter_runs(base, data, skip_ff):
                    while st["state"] == "ok" and st["inflight"] >= IO_WINDOW:
                        pump()
                        it = self.io_interrupted()
                        if it:
                            st["state"], st["err"] = it
                        elif time.time() - st["last"] > 15:
                            st["state"], st["err"] = "error", "write timeout (ไม่มี ack จาก firmware)"
                    if st["state"] == "ok":
                        it = self.io_interrupted()
                        if it:
                            st["state"], st["err"] = it
                    if st["state"] != "ok":
                        break
                    if st["inflight"] == 0:
                        st["last"] = time.time()
                    ser.write(f"WRITE_BIN:0x{addr:06X}:{len(run)}\n".encode() + run)
                    st["inflight"] += 1
                    sent += len(run)
                    pump()
                    self.io_progress("WRITE", done_base + scanned, total, t0)
                if st["state"] != "ok":
                    break
                done_base += len(data)

            # รอ ack ที่ค้างอยู่ให้ครบ (firmware ยังเขียน chunk ที่ส่งไปแล้วอยู่) กัน serial เหลื่อม
            idle_limit = 15 if st["state"] == "ok" else 3
            st["last"] = time.time()
            while st["inflight"] > 0 and time.time() - st["last"] < idle_limit:
                pump()
                if not self.is_connected():
                    st["state"], st["err"] = "error", "serial disconnected"
                    break
                self.io_should_stop()   # ให้ UI ตอบสนองต่อ (ไม่เปลี่ยนผล เพราะส่งครบแล้ว)
            if st["inflight"] > 0 and st["state"] == "ok":
                st["state"], st["err"] = "error", "write timeout (ack ไม่ครบ)"
            if st["state"] == "ok":
                self.io_progress("WRITE", total, total, t0)
            try:
                ser.reset_input_buffer()
            except Exception:
                pass
        except Exception as e:
            self.handle_disconnect(e)
            st["state"], st["err"] = "error", f"serial error: {e}"
        finally:
            self.busy = False
            try:
                ser.timeout = old_timeout
            except Exception:
                pass
        return st["state"], st["err"], sent

    def io_crc_remote(self, addr, length):
        """ ให้ชิป/ESP32 คำนวณ CRC32 ของช่วง addr..addr+length แล้วคืนค่า (None ถ้าไม่สำเร็จ) """
        r = self.execute_cmd_with_progress(f"CRC:0x{addr:06X}:{length}", ["CRC:"], show_progress=False)
        if r and r.startswith("CRC:"):
            try:
                return int(r[4:].strip(), 16)
            except ValueError:
                return None
        return None

    def io_record_mismatches(self, base, expected, actual):
        """ เทียบ expected/actual แล้วบันทึกเข้า FA (แยกตาม page จริง) คืนจำนวน byte ที่ต่าง """
        if expected == actual:
            return 0
        total = 0
        n = min(len(expected), len(actual))
        o = 0
        while o < n:
            a0 = base + o
            seg = min(n - o, ((a0 >> 8) + 1) * 256 - a0)  # ไม่ข้ามขอบ page
            e = expected[o:o + seg]
            a = actual[o:o + seg]
            if e != a:
                diffs = [i for i in range(seg) if e[i] != a[i]]
                first = diffs[0]
                total += len(diffs)
                self.record_fail_line(f"FAIL_ADDR:{a0 + first:06X}:{len(diffs)}:exp {e[first]:02X} got {a[first]:02X}")
            o += seg
        return total

    def io_show_fa_results(self):
        if self.closing:
            return
        self.update_fa_table_data()
        self.render_bitmap_grid()
        if self.failed_pages:
            self.notebook.select(self.tab_fa)

    def io_compare_segments(self, segs, name):
        """ เทียบ segs กับชิปทีละบล็อก 64KB ด้วย CRC32 (เร็ว)  ถ้า CRC ตรง = ข้าม
            ถ้าไม่ตรง (หรือ firmware ไม่รองรับ CRC) -> อ่านเต็มเฉพาะบล็อกนั้นแล้วบันทึก mismatch เข้า FA
            คืน (state, err, mismatch_bytes)  state = ok | aborted | error """
        total = sum(len(d) for _, d in segs)
        done = 0
        mism = 0
        t0 = time.time()
        for base, data in segs:
            pos = 0
            while pos < len(data):
                it = self.io_interrupted()
                if it:
                    return it[0], it[1], mism
                n = min(CRC_BLOCK, len(data) - pos)
                a0 = base + pos
                exp = bytes(data[pos:pos + n])
                got = self.io_crc_remote(a0, n)
                if not self.is_connected() or self.stop_requested:
                    st, er = self.io_fail("stopped")
                    return st, er, mism

                if got is not None and got == (zlib.crc32(exp) & 0xFFFFFFFF):
                    self.mark_tested(a0, n)
                else:
                    sub = 0
                    while sub < n:
                        it = self.io_interrupted()
                        if it:
                            return it[0], it[1], mism
                        m = min(IO_READ_CHUNK, n - sub)
                        blk = self.io_read_block(a0 + sub, m)
                        if blk is None:
                            st, er = self.io_fail(f"read failed @ 0x{a0 + sub:06X}")
                            return st, er, mism
                        mism += self.io_record_mismatches(a0 + sub, exp[sub:sub + m], blk)
                        self.mark_tested(a0 + sub, m)
                        sub += m
                pos += n
                done += n
                self.io_progress(name, done, total, t0)
        return "ok", "", mism

    # ---- 1) PROGRAM  (.hex -> chip) ----------------------------------------
    def cmd_io_program(self):
        if not self.check_jedec_requirement():
            return
        if not self.need_caps("WRITE_BIN", "READ_BIN"):
            return
        path = self.ent_io_file.get().strip()
        segs = self.load_hex_file(path)
        if not segs:
            return
        if not self.check_unlocked():
            return

        do_erase = self.var_io_erase.get()
        do_verify = self.var_io_verify.get()
        total = sum(len(d) for _, d in segs)
        sectors = set()
        for a, d in segs:
            sectors.update(range(a // 4096, (a + len(d) - 1) // 4096 + 1))
        sectors = sorted(sectors)
        lo = segs[0][0]
        hi = segs[-1][0] + len(segs[-1][1]) - 1

        if do_erase:
            warn = (f"จะ Erase {len(sectors)} sector (4KB) ก่อนเขียน — ข้อมูลเดิมใน sector เหล่านั้นจะหายทั้งหมด "
                    f"(รวมส่วนที่ไฟล์ไม่ได้ครอบคลุม)")
        else:
            warn = "⚠️ ไม่ Erase ก่อน — flash เปลี่ยน 1→0 ได้อย่างเดียว ผลอาจเพี้ยนถ้ายังไม่ได้ลบ"
        if not messagebox.askyesno(
                "⚡ Program File → Chip",
                f"ไฟล์: {os.path.basename(path)}\n{len(segs)} segment | {total:,} bytes\n"
                f"ช่วง 0x{lo:06X} - 0x{hi:06X}\n\n{warn}\n\nดำเนินการต่อหรือไม่?",
                default="no"):
            return

        self.io_log("=" * 42)
        self.io_log(f"⚡ PROGRAM {os.path.basename(path)} → chip")
        self.io_describe_segments(segs)
        self.io_log(f"   Erase first: {'YES' if do_erase else 'NO'} | Verify after: {'YES' if do_verify else 'NO'}")

        state, err = "ok", ""
        mism = 0
        t_all = time.time()
        self.clear_fa_data()      # ข้อมูลในชิปกำลังเปลี่ยน ผลทดสอบเก่าใช้ไม่ได้แล้ว
        self.clear_verified()
        self.io_begin()
        try:
            t_erase = t_write = t_verify = 0.0
            # --- phase 1: ERASE ---
            if do_erase:
                t0 = time.time()
                if len(sectors) >= self.n_sectors:
                    # ไฟล์ครอบคลุมทั้งชิป -> Chip Erase ครั้งเดียว แทน 512+ รอบ
                    self.update_phase_status("[ ERASE CHIP... ]")
                    r = self.execute_cmd_with_progress("ERASE_CHIP", ["ERASE_CHIP:OK"], show_progress=False)
                    if r != "ERASE_CHIP:OK":
                        state, err = self.io_fail("chip erase failed")
                    erase_desc = "chip erase"
                else:
                    for i, s in enumerate(sectors, 1):
                        it = self.io_interrupted()
                        if it:
                            state, err = it
                            break
                        r = self.execute_cmd_with_progress(f"ERASE:0x{s * 4096:06X}", ["ERASE:OK"], show_progress=False)
                        if not (r and r.startswith("ERASE:OK")):
                            state, err = self.io_fail(f"erase failed @ sector {s}")
                            break
                        self.io_progress("ERASE", i, len(sectors), t0)
                    erase_desc = f"{len(sectors)} sectors"
                t_erase = time.time() - t0
                self.io_log(f"   ⏱ ERASE   {t_erase:7.1f}s  ({erase_desc})")

            # --- phase 2: WRITE (binary + pipeline, ข้าม page 0xFF ถ้า Erase แล้ว) ---
            if state == "ok":
                t0 = time.time()
                state, err, sent = self.io_write_segments(segs, do_erase, total)
                t_write = time.time() - t0
                self.io_log(f"   ⏱ WRITE   {t_write:7.1f}s  (ส่งจริง {sent:,} B จากไฟล์ {total:,} B | "
                            f"{sent / max(t_write, 0.001) / 1024:.0f} KB/s)")

            # --- phase 3: VERIFY (CRC32) ---
            if state == "ok" and do_verify:
                t0 = time.time()
                state, err, mism = self.io_compare_segments(segs, "VERIFY")
                t_verify = time.time() - t0
                self.io_log(f"   ⏱ VERIFY  {t_verify:7.1f}s")
        finally:
            self.io_end()

        if state != "ok":
            self.result_partial = True
        dt = time.time() - t_all
        if state == "ok":
            if do_verify and mism:
                self.io_log(f"🔴 PROGRAMMED but VERIFY FAILED: {mism:,} mismatched bytes in {len(self.failed_pages)} page(s) "
                            f"({dt:.1f}s) — ดูแท็บ Failure Analysis")
            elif do_verify:
                self.io_log(f"🟢 PROGRAM + VERIFY OK: {total:,} bytes ({dt:.1f}s)")
            else:
                self.io_log(f"✅ Programmed {total:,} bytes ({dt:.1f}s) — ไม่ได้ Verify")
            if not self.closing and not (do_verify and mism):
                messagebox.showinfo("Program complete", f"เขียน {total:,} bytes เสร็จแล้ว ({dt:.1f}s)")
        elif state == "aborted":
            self.io_log("[ABORTED] Program stopped by user — ⚠️ ชิปอาจถูกเขียนไม่ครบ")
        else:
            self.io_log(f"❌ Program failed: {err} — ⚠️ ชิปอาจถูกเขียนไม่ครบ")

        self.io_show_fa_results()

    # ---- 2) COMPARE  (.hex vs chip) ----------------------------------------
    def cmd_io_compare(self):
        if not self.check_jedec_requirement():
            return
        if not self.need_caps("READ_BIN"):
            return
        path = self.ent_io_file.get().strip()
        if not path:
            self.cmd_io_browse()
            path = self.ent_io_file.get().strip()
            if not path:
                return
        segs = self.load_hex_file(path)
        if not segs:
            return
        total = sum(len(d) for _, d in segs)

        self.io_log("=" * 42)
        self.io_log(f"⚖️ COMPARE {os.path.basename(path)} vs chip")
        self.io_describe_segments(segs)
        self.io_begin()
        self.clear_fa_data()
        self.clear_verified()
        t0 = time.time()
        try:
            state, err, mism = self.io_compare_segments(segs, "COMPARE")
        finally:
            self.io_end()

        if state != "ok":
            self.result_partial = True
        dt = time.time() - t0
        if state == "ok":
            if mism:
                self.io_log(f"🔴 DIFFERENT: {mism:,} mismatched bytes in {len(self.failed_pages)} page(s) "
                            f"({dt:.1f}s) — ดูแท็บ Failure Analysis")
            else:
                self.io_log(f"🟢 IDENTICAL: ข้อมูลในไฟล์ {total:,} bytes ตรงกับชิปทุก byte ({dt:.1f}s)")
        elif state == "aborted":
            self.io_log("[ABORTED] Compare stopped by user (ผลเป็นเพียงบางส่วน)")
        else:
            self.io_log(f"❌ Compare failed: {err}")

        if self.tested_sectors or self.failed_pages:
            self.io_show_fa_results()

    # ---- 3) EXPORT  (chip -> .hex) -----------------------------------------
    def cmd_io_export(self):
        if not self.check_jedec_requirement():
            return
        if not self.need_caps("READ_BIN"):
            return
        if not self.read_target_entries(self.ent_io_addr, self.ent_io_len):
            return
        addr, length = self.target_hex_addr, self.target_len

        ts = time.strftime("%Y%m%d_%H%M%S")
        path = filedialog.asksaveasfilename(
            defaultextension=".hex",
            initialfile=f"dump_0x{addr:06X}_{length}B_{ts}.hex",
            filetypes=[("Intel HEX", "*.hex"), ("All Files", "*.*")],
            title="Export Flash as Intel HEX")
        if not path:
            return

        tmp = path + ".part"  # เขียนลงไฟล์ชั่วคราวก่อน กันได้ไฟล์ที่ไม่ครบแต่ดูเหมือนสมบูรณ์
        skip_ff = self.var_io_skipff.get()
        sha = hashlib.sha256()
        state, err = "ok", ""
        t0 = time.time()
        self.io_log("=" * 42)
        self.io_log(f"📤 EXPORT 0x{addr:06X} - 0x{addr + length - 1:06X} ({length:,} B) -> {os.path.basename(path)}"
                    f"{' (skip 0xFF records)' if skip_ff else ''}")
        self.io_begin()
        try:
            with open(tmp, "w", newline="\r\n", encoding="ascii") as f:
                writer = IntelHexWriter(f, skip_ff=skip_ff)
                done = 0
                while done < length:
                    it = self.io_interrupted()
                    if it:
                        state, err = it
                        break
                    n = min(IO_READ_CHUNK, length - done)
                    blk = self.io_read_block(addr + done, n)
                    if blk is None:
                        state, err = self.io_fail(f"read failed @ 0x{addr + done:06X}")
                        break
                    writer.write(addr + done, blk)
                    sha.update(blk)
                    done += n
                    self.io_progress("EXPORT", done, length, t0)
                if state == "ok":
                    writer.finish()
        except OSError as e:
            state, err = "error", f"file error: {e}"
        finally:
            self.io_end()

        if state == "ok":
            try:
                os.replace(tmp, path)
            except OSError as e:
                state, err = "error", f"cannot save file: {e}"
        if state != "ok":
            try:
                os.remove(tmp)
            except OSError:
                pass

        dt = time.time() - t0
        if state == "ok":
            self.io_log(f"✅ Export complete in {dt:.1f}s | data SHA-256: {sha.hexdigest()}")
            if not self.closing:
                messagebox.showinfo("Export complete", f"บันทึกแล้ว: {path}\nData SHA-256:\n{sha.hexdigest()}")
        elif state == "aborted":
            self.io_log("[ABORTED] Export stopped by user (ไม่ได้บันทึกไฟล์)")
        else:
            self.io_log(f"❌ Export failed: {err}")

    # =========================================================================
    # SYSTEM OPERATIONS & HANDLERS
    # =========================================================================
    def ops_log(self, text):
        if self.closing:
            return
        try:
            self.txt_ops_log.config(state="normal")
            self.txt_ops_log.insert(tk.END, text + "\n")
            self.txt_ops_log.see(tk.END)
            self.txt_ops_log.config(state="disabled")
        except tk.TclError:
            pass

    def cmd_clear_log(self):
        self.txt_ops_log.config(state="normal")
        self.txt_ops_log.delete('1.0', tk.END)
        self.txt_ops_log.config(state="disabled")

    def refresh_ports(self):
        ports = [port.device for port in serial.tools.list_ports.comports()]
        self.port_cb['values'] = ports
        if ports:
            self.port_cb.current(0)

    def clamp_freq_to_chip(self):
        """ ถ้าชิปที่ตรวจพบมีเพดานความเร็ว SPI (เช่น SST25PF040C) และค่าที่เลือกเกิน -> ลดลงมาที่ค่าสูงสุดที่ไม่เกินเพดาน
            คืน True ถ้ามีการปรับค่า """
        if not self.max_spi_mhz:
            return False
        vals = [int(v.split()[0]) for v in self.freq_cb['values']]
        idx = self.freq_cb.current()
        if idx < 0 or vals[idx] <= self.max_spi_mhz:
            return False
        allowed = [i for i, v in enumerate(vals) if v <= self.max_spi_mhz]
        if not allowed:
            return False
        self.freq_cb.current(allowed[-1])
        self.ops_log(f"[SYSTEM] ⚠️ ชิปนี้รองรับ SPI สูงสุดประมาณ {self.max_spi_mhz} MHz — ปรับเป็น {vals[allowed[-1]]} MHz อัตโนมัติ")
        return True

    def on_freq_changed(self, event=None):
        if self.is_connected():
            if self.busy or self.loop_running or self.job_running:
                self.ops_log("[SYSTEM] ⚠️ Cannot change SPI frequency while an operation is running.")
                return
            self.clamp_freq_to_chip()
            freq_str = self.freq_cb.get().split(" ")[0]
            resp = self.send_raw_cmd(f"SET_FREQ:{freq_str}", "FREQ:")
            if resp and resp.startswith("FREQ:OK"):
                self.ops_log(f"[SYSTEM] SPI Frequency changed to {freq_str} MHz")

    def toggle_connection(self):
        if self.is_connected():
            if self.busy or self.job_running:
                messagebox.showwarning("Busy", "มีงานกำลังทำงานอยู่ กรุณากด STOP ก่อนตัดการเชื่อมต่อ")
                return
            self.stop_requested = True
            self.loop_running = False
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
            self.set_led_status(False)
        else:
            port = self.port_cb.get()
            if not port:
                messagebox.showerror("Error", "No COM Port selected!")
                return
            try:
                # ตั้ง DTR/RTS ก่อนเปิดพอร์ต เพื่อไม่ให้ ESP32 ถูก reset ตอนเปิด
                self.ser = serial.Serial()
                self.ser.port = port
                self.ser.baudrate = BAUD_RATE
                self.ser.timeout = 3
                self.ser.dtr = False
                self.ser.rts = False
                self.ser.open()
                end_wait = time.time() + 1.8   # รอ ESP32 พร้อม โดยไม่บล็อก UI
                while time.time() < end_wait:
                    self.root.update()
                    time.sleep(0.02)
                self.ser.reset_input_buffer()
                self.set_led_status(True)
                self.on_freq_changed()
            except Exception as e:
                self.ser = None
                messagebox.showerror("Error", f"Failed to connect: {e}")
                self.set_led_status(False)

    def send_raw_cmd(self, command, expect=None, timeout=3.0):
        """ ส่งคำสั่งแล้วอ่านทีละบรรทัดจนเจอบรรทัดที่ขึ้นต้นด้วย expect (ข้ามขยะ/boot log) """
        if not self.is_connected() or self.busy:
            return None
        self.busy = True
        ser = self.ser
        old_timeout = ser.timeout
        try:
            ser.reset_input_buffer()
            ser.write((command + "\n").encode('utf-8'))
            ser.timeout = 0.1
            buf = bytearray()
            end = time.time() + timeout
            while time.time() < end:
                self.root.update()
                line = self.read_line(ser, buf)
                if not line:
                    continue
                if expect is None or line.startswith(expect) or line.startswith("ERR:"):
                    return line
            return None
        except Exception:
            return None
        finally:
            self.busy = False
            try:
                ser.timeout = old_timeout
            except Exception:
                pass

    def execute_cmd_with_progress(self, command, expected_end_tokens, timeout=60.0, show_progress=True):
        """ timeout เป็น idle timeout: นับจากบรรทัดล่าสุดที่ได้รับ (PROGRESS ที่ส่งมาเรื่อยๆ ถือว่ายังไม่ค้าง) """
        if not self.is_connected():
            messagebox.showwarning("Warning", "Please connect to COM Port first!")
            return None
        if self.busy:
            self.ops_log("[WARN] Another command is still running.")
            return None

        self.busy = True
        self.stop_requested = False
        if show_progress:
            self.update_progress(0)

        ser = self.ser
        old_timeout = ser.timeout
        final_resp = None
        buf = bytearray()  # สะสมข้อมูลจนครบบรรทัด
        try:
            ser.reset_input_buffer()
            ser.write((command + "\n").encode('utf-8'))

            ser.timeout = 0.1
            start_time = time.time()

            while True:
                self.root.update()
                if self.stop_requested:
                    # cmd_stop ส่ง STOP ไปแล้ว ไม่ส่งซ้ำ แต่รอ ABORTED แล้วเคลียร์ buffer
                    if command.startswith("VERIFY"):
                        self.result_partial = True
                    self.ops_log("[ABORTED] Operation stopped by user!")
                    self.drain_after_stop()
                    self.update_progress(0)
                    self.update_phase_status("[ State: IDLE ]")
                    break

                if time.time() - start_time > timeout:
                    if command.startswith("VERIFY"):
                        self.result_partial = True
                    self.ops_log("[ERROR] Operation timed out (no data from ESP32)! Sending STOP...")
                    try:
                        ser.write(b"STOP\n")  # สั่ง ESP32 หยุดด้วย ไม่ปล่อยให้ค้างทำงานต่อ
                    except Exception:
                        pass
                    self.drain_after_stop()
                    break

                line = self.read_line(ser, buf)
                if not line:
                    continue
                start_time = time.time()  # มีข้อมูลเข้า = ยังไม่ค้าง (idle timeout)

                if line.startswith("PROGRESS:"):
                    if not show_progress:
                        continue
                    try:
                        pct = int(line.split(":")[1])
                        self.update_progress(pct)
                    except (ValueError, IndexError):
                        pass
                elif line.startswith("FAIL_ADDR:"):
                    self.record_fail_line(line)
                elif line == "ABORTED":
                    if command.startswith("VERIFY"):
                        self.result_partial = True
                    self.ops_log("[ABORTED] Hardware operation canceled.")
                    self.update_progress(0)
                    self.update_phase_status("[ State: IDLE ]")
                    break
                elif line.startswith("ERR:"):
                    # firmware ตอบ error -> เลิกรอทันที ไม่รอจน timeout
                    if command.startswith("VERIFY"):
                        self.result_partial = True
                    self.ops_log(f"[FIRMWARE ERROR] {line}")
                    self.io_log(f"[FIRMWARE ERROR] {line}")
                    break
                else:
                    for token in expected_end_tokens:
                        if line.startswith(token) or line == token:
                            final_resp = line
                            break
                    if final_resp:
                        break

            return final_resp
        except Exception as e:
            # สาย USB หลุด / พอร์ตพัง -> หยุด loop + ปิดพอร์ต + เคลียร์ self.ser
            self.handle_disconnect(e)
            return None
        finally:
            self.busy = False
            try:
                ser.timeout = old_timeout
            except Exception:
                pass

    def get_custom_hex_val(self):
        return self.normalize_hex_byte(self.ent_custom_hex.get(), "AA")

    def run_all_pattern_sweep_engine(self):
        if not self.check_jedec_requirement():
            return
        if not self.is_connected():
            messagebox.showwarning("Warning", "Please connect to COM Port first!")
            return
        if not self.check_unlocked():
            return

        is_loop = 0
        self.stop_requested = False
        self.busy = True

        self.clear_fa_data()
        self.clear_verified()
        sweep_custom = SWEEP_CUSTOM_HEX  # firmware ฮาร์ดโค้ด pattern 4 = 0xA5

        self.ops_log("\n==========================================")
        self.ops_log(f"🚀 STARTING ALL-PATTERN FULL-CHIP SWEEP ({self.chip_label})")
        self.ops_log("==========================================")

        ser = self.ser
        old_timeout = ser.timeout
        buf = bytearray()
        sweep_done = False
        try:
            ser.reset_input_buffer()
            ser.write(f"ALL_PAT_START:{is_loop}\n".encode('utf-8'))

            pat_names = ["0xFF", "0x00", "0xAA", "0x55", f"Custom (0x{sweep_custom})", "Pseudo-Random", "Alt 0xAA/0x55", "Inc (0x00-0xFF)"]
            curr_cycle = 1
            curr_pat = 0
            curr_phase = "START"

            ser.timeout = 0.1

            last_rx = time.time()
            while not self.stop_requested:
                self.root.update()
                line = self.read_line(ser, buf)
                if not line:
                    if time.time() - last_rx > 60.0:
                        self.ops_log("[ERROR] Sweep timed out (no data from ESP32 for 60s)! Sending STOP...")
                        try:
                            ser.write(b"STOP\n")
                        except Exception:
                            pass
                        self.drain_after_stop()
                        break
                    continue
                last_rx = time.time()

                if line.startswith("SWEEP_CYCLE_START:"):
                    curr_cycle = int(line.split(":")[1])
                    self.ops_log(f"\n🔄 --- Sweep Cycle #{curr_cycle} ---")

                elif line.startswith("PAT_START:"):
                    curr_pat = int(line.split(":")[1])
                    self.set_verified(curr_pat, sweep_custom, 0, self.chip_size)
                    p_name = pat_names[curr_pat] if curr_pat < len(pat_names) else f"#{curr_pat}"
                    self.ops_log(f"  ▶ Pattern #{curr_pat} ({p_name})...")
                    self.update_phase_status(f"[ Cycle #{curr_cycle} | Pat: #{curr_pat} ]")

                elif line.startswith("PHASE:"):
                    curr_phase = line.split(":")[1]
                    p_name = pat_names[curr_pat] if curr_pat < len(pat_names) else f"#{curr_pat}"
                    self.update_phase_status(f"[ Pat: #{curr_pat} ({p_name}) | Phase: {curr_phase} ]")

                elif line.startswith("PROGRESS:"):
                    try:
                        pct = int(line.split(":")[1])
                        self.update_progress(pct)
                    except (ValueError, IndexError):
                        pass

                elif line.startswith("FAIL_ADDR:"):
                    self.record_fail_line(line)

                elif line.startswith("PAT_DONE:"):
                    parts = line.split(":")
                    pat_id = int(parts[1])
                    p_name = pat_names[pat_id] if pat_id < len(pat_names) else f"#{pat_id}"
                    self.ops_log(f"  🟢 Pat #{pat_id} ({p_name}) Phase Done")

                elif line.startswith("SWEEP_CYCLE_DONE:"):
                    c_num = line.split(":")[1]
                    self.ops_log(f"✅ Sweep Cycle #{c_num} Completed!")
                    self.mark_all_tested()  # ทั้งชิปถูกทดสอบแล้ว (ทั้งระดับ sector และ page)
                    sweep_done = True
                    break

                elif line == "ABORTED":
                    self.ops_log("[ABORTED] Sweep operation canceled by user.")
                    break

                elif line.startswith("ERR:"):
                    self.ops_log(f"[FIRMWARE ERROR] {line}")
                    break

            if self.stop_requested:
                self.ops_log("[ABORTED] Sweep operation stopped by user.")
                self.drain_after_stop()
        except Exception as e:
            self.handle_disconnect(e)
        finally:
            self.busy = False
            try:
                ser.timeout = old_timeout
            except Exception:
                pass

        if not sweep_done:
            self.result_partial = True
        if self.closing:
            return
        self.update_progress(0)
        self.update_phase_status("[ State: IDLE ]")

        self.update_fa_table_data()
        self.render_bitmap_grid()
        if self.failed_pages:
            self.notebook.select(self.tab_fa)

    def cmd_standalone_erase_chip(self):
        if not self.check_jedec_requirement():
            return
        if not self.check_unlocked():
            return
        if messagebox.askyesno("Confirm Chip Erase", f"Are you sure you want to erase the ENTIRE CHIP ({self.chip_label})?"):
            self.update_phase_status("[ Phase: ERASING CHIP... ]")
            self.ops_log(f"[ACTION] Erasing ENTIRE CHIP ({self.chip_label})... Please wait...")
            resp = self.execute_cmd_with_progress("ERASE_CHIP", ["ERASE_CHIP:OK"])
            if resp == "ERASE_CHIP:OK":
                self.clear_verified()
                self.ops_log("[SUCCESS] 💥 Entire Chip Erased Successfully!")
            self.update_phase_status("[ State: IDLE ]")

    def cmd_execute_action(self):
        if not self.check_jedec_requirement():
            return

        mode = self.op_mode_cb.get()
        scope = self.scope_cb.get()
        is_entire = "Entire" in scope

        if "Sweep" in mode:
            self.run_all_pattern_sweep_engine()
            return

        # อ่าน + validate จากช่องกรอกก่อนสั่งงาน (Erase Sector ใช้เฉพาะ address)
        if "Erase Sector" in mode:
            if not self.read_target_entries(self.ent_addr, None):
                return
        elif not is_entire:
            if not self.read_target_entries(self.ent_addr, self.ent_len):
                return

        # เก็บค่า target เป็นตัวแปร local (ระหว่างรอ root.update() ผู้ใช้อาจแก้ช่องกรอกได้)
        t_addr = self.target_hex_addr
        t_len = self.target_len
        addr = f"0x{t_addr:06X}"
        length = str(t_len)
        pat_idx = int(self.pat_cb.get().split(":")[0])
        custom_hex = self.get_custom_hex_val()

        if "Write Pattern" in mode:
            if not self.check_unlocked():
                return
            self.update_phase_status("[ Phase: WRITING... ]")
            self.clear_verified()  # ข้อมูลเปลี่ยนแล้ว ไม่ให้ Hex Viewer ไฮไลต์ตาม pattern เก่า
            self.ops_log("[NOTE] ⚠️ Write Pattern ไม่ได้ Erase ก่อน — flash เปลี่ยน 1→0 ได้อย่างเดียว ถ้ายังไม่ลบ ผลอาจเพี้ยน")
            if is_entire:
                self.ops_log(f"[ACTION] Writing Pattern #{pat_idx} to ENTIRE CHIP ({self.chip_label})...")
                t0 = time.time()
                resp = self.execute_cmd_with_progress(f"WRITE_FULL_PAT:{pat_idx}:{custom_hex}", ["WRITE_PAT:OK"])
                t1 = time.time()
                if resp == "WRITE_PAT:OK":
                    self.ops_log(f"[SUCCESS] 🚀 Full Chip Written in {t1 - t0:.2f}s!")
            else:
                self.ops_log(f"[ACTION] Writing Pattern #{pat_idx} to {addr} (Len: {length} bytes)...")
                t0 = time.time()
                resp = self.execute_cmd_with_progress(f"WRITE_PAT:{addr}:{length}:{pat_idx}:{custom_hex}", ["WRITE_PAT:OK"])
                t1 = time.time()
                if resp == "WRITE_PAT:OK":
                    self.ops_log(f"[SUCCESS] Pattern Written in {t1 - t0:.3f}s!")
            self.update_phase_status("[ State: IDLE ]")

        elif "Verify Pattern" in mode:
            self.update_phase_status("[ Phase: VERIFYING... ]")
            self.clear_fa_data()

            if is_entire:
                self.set_verified(pat_idx, custom_hex, 0, self.chip_size)
                self.ops_log(f"[ACTION] Verifying ENTIRE CHIP with Pattern #{pat_idx}...")
                t0 = time.time()
                resp = self.execute_cmd_with_progress(f"VERIFY_FULL_PAT:{pat_idx}:{custom_hex}", ["VERIFY:OK", "VERIFY:FAIL:"])
                t1 = time.time()
                if resp == "VERIFY:OK":
                    self.ops_log(f"[PASSED] 🟢 Full Chip Verification PASSED in {t1 - t0:.2f}s!")
                elif resp and resp.startswith("VERIFY:FAIL:"):
                    cnt, where = self.parse_verify_fail(resp)
                    self.ops_log(f"[FAILED] 🔴 Full Chip Verification FAILED! ({cnt} errors). First Mismatch @ {where}")
                if resp and (resp == "VERIFY:OK" or resp.startswith("VERIFY:FAIL:")):
                    self.mark_all_tested()  # ทั้ง OK และ FAIL ถือว่าทดสอบทั้งชิปแล้ว
            else:
                self.set_verified(pat_idx, custom_hex, t_addr, t_len)
                self.ops_log(f"[ACTION] Verifying Pattern #{pat_idx} at {addr} (Len: {length} bytes)...")
                t0 = time.time()
                resp = self.execute_cmd_with_progress(f"VERIFY:{addr}:{length}:{pat_idx}:{custom_hex}", ["VERIFY:OK", "VERIFY:FAIL:"])
                t1 = time.time()
                if resp and (resp == "VERIFY:OK" or resp.startswith("VERIFY:FAIL:")):
                    self.mark_tested(t_addr, t_len)

                if resp == "VERIFY:OK":
                    self.ops_log(f"[PASSED] 🟢 Verification PASSED (0 Errors) in {t1 - t0:.3f}s!")
                elif resp and resp.startswith("VERIFY:FAIL:"):
                    cnt, where = self.parse_verify_fail(resp)
                    self.ops_log(f"[FAILED] 🔴 Verification FAILED! ({cnt} errors). First Mismatch @ {where}")

            self.update_phase_status("[ State: IDLE ]")

            self.update_fa_table_data()
            self.render_bitmap_grid()
            if self.failed_pages:
                self.notebook.select(self.tab_fa)

        elif "Erase Sector" in mode:
            if not self.check_unlocked():
                return
            self.update_phase_status("[ Phase: ERASING... ]")
            sec_addr = f"0x{(t_addr & ~0xFFF):06X}"
            self.ops_log(f"[ACTION] Erasing Sector at {sec_addr}...")
            resp = self.execute_cmd_with_progress(f"ERASE:{sec_addr}", ["ERASE:OK"])
            # firmware ตอบ "ERASE:OK:0xADDR" -> ต้องใช้ startswith
            if resp and resp.startswith("ERASE:OK"):
                self.clear_verified()
                self.ops_log(f"[SUCCESS] Sector {sec_addr} Erased.")
            self.update_phase_status("[ State: IDLE ]")

    def cmd_read_id(self):
        if not self.is_connected():
            messagebox.showwarning("Warning", "Please connect to COM Port first!")
            return
        if not self.ensure_idle():
            return
        resp = self.execute_cmd_with_progress("READ_ID", ["ID:"])
        if resp and resp.startswith("ID:"):
            id_str = resp[3:].strip()
            self.lbl_jedec.config(text=f"JEDEC ID: {id_str}")
            dev_name = JEDEC_DB.get(id_str)
            if dev_name is None:
                self.jedec_read_valid = False
                self.lbl_device.config(text="Device: Unknown / Unsupported (รองรับ SST26VF และ SST25PF040C)", foreground="#FF3B30")
                if id_str in ("00 00 00", "FF FF FF"):
                    messagebox.showwarning("Warning", f"อ่านได้ค่า JEDEC ID ({id_str}) ซึ่งไม่ถูกต้อง กรุณาเช็กการเชื่อมต่อสาย IC!")
                else:
                    messagebox.showwarning("Warning", f"JEDEC ID {id_str} ไม่ใช่ชิปที่เครื่องมือนี้รองรับ (SST26VF / SST25PF040C)")
                return
            self.lbl_device.config(text=f"Device: {dev_name}", foreground="#444444")
            self.jedec_read_valid = True
            self.device_name = dev_name
            self.jedec_id_str = id_str
            self.apply_chip_size(CHIP_BY_CAP.get(int(id_str.split()[2], 16), DEFAULT_CHIP_SIZE))
            self.ops_log(f"[SYSTEM] ✅ Check JEDEC ID Validated: {id_str} ({dev_name})")

            if id_str == "BF 25 8D":
                self.ops_log("[NOTE] ⚠️ ID นี้ SST25VF040B ใช้ร่วมกัน (แต่ไม่รองรับ Page Program 256B) — ตรวจเบอร์ที่ตัวชิปให้เป็น SST25PF040C")

            # ปรับเพดานความเร็ว SPI ตามรุ่น (ถ้ามี) แล้วส่งค่าใหม่ให้ firmware
            self.max_spi_mhz = MAX_SPI_MHZ_BY_ID.get(id_str)
            if self.max_spi_mhz:
                self.on_freq_changed()

            self.check_firmware_version()
        else:
            self.jedec_read_valid = False
            if self.is_connected():  # ถ้าหลุดการเชื่อมต่อ handle_disconnect แจ้งไปแล้ว
                messagebox.showerror("Error", "Failed to read JEDEC ID")

    def cmd_unlock(self):
        if not self.check_jedec_requirement():
            return
        resp = self.execute_cmd_with_progress("UNLOCK", ["UNLOCK:OK"])
        if resp == "UNLOCK:OK":
            messagebox.showinfo("Success", "Global Block Protection Unlocked!")
            self.update_lock_ui(True)
            self.cmd_read_regs()
        else:
            if self.is_connected():
                messagebox.showerror("Error", "Unlock failed (ดู Operation Log สำหรับรายละเอียดจาก firmware)")
            self.update_lock_ui(False)

    def cmd_read_regs(self):
        if not self.check_jedec_requirement():
            return
        resp = self.execute_cmd_with_progress("READ_REGS", ["REGS:"])
        parts = resp.split(":") if resp else []
        if resp and resp.startswith("REGS:") and len(parts) >= 3:  # กัน IndexError
            stat_hex, cfg_hex = parts[1], parts[2]
            self.lbl_stat_reg.config(text=f"SR(0x05): 0x{stat_hex}")
            if cfg_hex.upper() == "NA":   # SST25 ไม่มี Config Register
                self.lbl_cfg_reg.config(text="CR(0x35): n/a")
            else:
                self.lbl_cfg_reg.config(text=f"CR(0x35): 0x{cfg_hex}")
        else:
            if self.is_connected():
                messagebox.showerror("Error", "Failed to read registers")


if __name__ == "__main__":
    root = tk.Tk()
    app = FlashProgrammerGUI(root)
    root.mainloop()