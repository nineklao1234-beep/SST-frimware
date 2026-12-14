#include <Arduino.h>
#include <SPI.h>

// =========================================================================
// HARDWARE PIN DEFINITIONS (ESP32 <-> SST25 / SST26VF Family)
// =========================================================================
#define PIN_CS    5
#define PIN_SCK   18
#define PIN_MISO  19
#define PIN_MOSI  23
#define PIN_WP    4   // Write Protect (High = Normal Mode)
#define PIN_HOLD  2   // Hold (High = Normal Mode)

// =========================================================================
// FLASH MEMORY SPECIFICATION
// =========================================================================
uint32_t flash_size_bytes = 0x200000; // Default: 2MB / 16Mbit
#define SECTOR_SIZE_BYTES 4096
#define PAGE_SIZE_BYTES   256
#define BLOCK_BUF_SIZE    4096
#define BAUD_RATE         921600   // ต้องตรงกับ BAUD_RATE ใน GUI (ถ้าจะใช้ 2000000 ให้แก้ทั้งสองฝั่ง)

// SST26VF080A และ SST25PF040C ไม่มี Global Unlock (0x98) / BPR
// -> ปลดล็อกด้วย WREN (หรือ EWSR) + WRSR(0x00)
static bool g_bp_unlock_mode = false;

// ชิปตระกูล SST25 (เช่น SST25PF040C): ไม่มี Config Register (0x35)
static bool g_is_sst25 = false;

// ความยาว BPR ของแต่ละรุ่น (ชุด ...B)  *** ต้องตรวจกับ datasheet รุ่นที่ใช้ ***
// แก้ค่าได้ที่ฟังก์ชันนี้ที่เดียว
#define BPR_LEN_MAX 18
static uint8_t g_bpr_len = 18;
static uint8_t bprLenForCap(uint8_t cap) {
    switch (cap) {
        case 0x41: return 18;   // SST26VF016B  (ตรวจ datasheet)
        case 0x42: return 18;   // SST26VF032B  (ตรวจ datasheet — บางเอกสารระบุสั้นกว่านี้)
        case 0x43: return 18;   // SST26VF064B  (ตรวจ datasheet)
        default:   return 18;
    }
}

// Global SPI Settings
uint32_t spi_freq = 10000000;
SPISettings spiSettings(spi_freq, MSBFIRST, SPI_MODE0);

// Global Static RAM Buffers
static uint8_t rx_buf[BLOCK_BUF_SIZE];
static uint8_t tx_buf[BLOCK_BUF_SIZE];   // dummy bytes สำหรับอ่าน (ศูนย์เสมอ)
static uint8_t wr_buf[BLOCK_BUF_SIZE];   // buffer สำหรับ WRITE_DATA
static char    out_buf[5 + BLOCK_BUF_SIZE * 3 + 4];  // buffer ส่งออก DATA:

// =========================================================================
// SERIAL LINE READER (non-blocking, char buffer — ไม่ใช้ String)
// =========================================================================
#define LINE_BUF_SIZE (BLOCK_BUF_SIZE * 2 + 64)
static char   line_buf[LINE_BUF_SIZE];
static size_t line_len = 0;
static bool   line_overflow = false;

// คืน true เมื่อได้บรรทัดครบใน line_buf (caller ต้องตั้ง line_len = 0 หลังใช้)
static bool pollLine() {
    while (Serial.available()) {
        int c = Serial.read();
        if (c < 0) break;
        if (c == '\r') continue;
        if (c == '\n') {
            if (line_overflow) {
                line_overflow = false;
                line_len = 0;
                Serial.println("ERR:LINE_TOO_LONG");
                continue;
            }
            line_buf[line_len] = 0;
            return true;
        }
        if (line_len < LINE_BUF_SIZE - 1) line_buf[line_len++] = (char)c;
        else line_overflow = true;
    }
    return false;
}

// =========================================================================
// ABORT FLAG (STOP handling) — non-blocking, ไม่กินคำสั่งอื่น, ไม่บล็อก
// =========================================================================
static bool g_abort = false;
static bool g_poll_stop = true;   // false ระหว่าง WRITE_BIN: ห้าม checkStop() กินข้อมูล binary ของ chunk ถัดไป
static char    stop_acc[16];
static uint8_t stop_len = 0;
static bool    stop_ovf = false;

static bool checkStop() {
    if (g_abort) return true;
    if (!g_poll_stop) return false;
    while (Serial.available()) {
        int c = Serial.read();
        if (c < 0) break;
        if (c == '\r') continue;
        if (c == '\n') {
            bool is_stop = !stop_ovf && stop_len == 4 && memcmp(stop_acc, "STOP", 4) == 0;
            stop_len = 0;
            stop_ovf = false;
            if (is_stop) {
                g_abort = true;
                Serial.println("ABORTED");
                return true;
            }
        } else {
            if (stop_len < sizeof(stop_acc)) stop_acc[stop_len++] = (char)c;
            else stop_ovf = true;
        }
    }
    return false;
}

// =========================================================================
// SST25 / SST26VF SPI INSTRUCTION CODES
// =========================================================================
#define CMD_READ_ID       0x9F
#define CMD_READ_STATUS   0x05
#define CMD_READ_CONFIG   0x35
#define CMD_WRITE_STATUS  0x01
#define CMD_WRITE_ENABLE  0x06
#define CMD_EWSR          0x50   // Enable Write Status Register (SST25 รุ่นเก่าใช้แทน WREN ก่อน WRSR)
#define CMD_GLOBAL_UNLOCK 0x98
#define CMD_READ_BPR      0x72
#define CMD_SECTOR_ERASE  0x20
#define CMD_CHIP_ERASE    0xC7
#define CMD_PAGE_PROGRAM  0x02
#define CMD_READ_DATA     0x03

#define SR_BUSY   0x01
#define SR_WEL    0x02
#define SR_BP_ALL 0x3C
#define SR_BPL    0x80

// =========================================================================
// FUNCTION PROTOTYPES
// =========================================================================
void updateSpiSettings(uint32_t freq_hz);
uint8_t readStatusRegister();
uint8_t readConfigRegister();
void writeEnable();
bool waitBusyWithProgress(uint32_t timeout_ms, uint32_t total_expected_ms = 0);
bool unlockProtection();
bool unlockProtectionBPR();
bool unlockProtectionStatusReg();
bool eraseSector(uint32_t raw_addr, bool quiet = false);
bool eraseChip();
uint8_t getPatternByte(uint32_t offset, uint8_t pat_type, uint8_t custom_hex);
bool writePage(uint32_t addr, uint8_t *data, uint16_t len);
bool writePatternRange(uint32_t start_addr, uint32_t len, uint8_t pat_type, uint8_t custom_hex);
bool verifyPatternRange(uint32_t start_addr, uint32_t len, uint8_t pat_type, uint8_t custom_hex);
void runAllPatternSweep(bool is_loop);
void readDataHex(uint32_t start_addr, uint32_t len);

static bool rangeOk(uint32_t addr, uint32_t len) {
    return len > 0 && addr < flash_size_bytes && len <= flash_size_bytes - addr;
}

// =========================================================================
// HELPER & LOW-LEVEL FUNCTIONS
// =========================================================================
void updateSpiSettings(uint32_t freq_hz) {
    spi_freq = freq_hz;
    spiSettings = SPISettings(spi_freq, MSBFIRST, SPI_MODE0);
}

uint8_t readStatusRegister() {
    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_READ_STATUS);
    uint8_t stat = SPI.transfer(0x00);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();
    return stat;
}

uint8_t readConfigRegister() {
    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_READ_CONFIG);
    uint8_t cfg = SPI.transfer(0x00);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();
    return cfg;
}

void writeEnable() {
    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_WRITE_ENABLE);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();
}

bool waitBusyWithProgress(uint32_t timeout_ms, uint32_t total_expected_ms) {
    uint32_t start_time = millis();
    int last_pct = -1;

    while (readStatusRegister() & SR_BUSY) {
        uint32_t elapsed = millis() - start_time;

        if (elapsed > timeout_ms) {
            Serial.println("ERR:TIMEOUT");
            return false;
        }

        if (checkStop()) return false;

        if (total_expected_ms > 0) {
            int pct = (int)((elapsed * 100UL) / total_expected_ms);
            if (pct > 99) pct = 99;
            if (pct != last_pct) {
                Serial.printf("PROGRESS:%d\n", pct);
                last_pct = pct;
            }
        }

        // Page Program ใช้ ~1 ms: ไม่บังคับรอ 1 ms เต็ม / งานนาน (erase) ค่อย delay(1)
        if (timeout_ms > 100) delay(1); else delayMicroseconds(20);
    }
    return true;
}

bool unlockProtection() {
    if (g_bp_unlock_mode) return unlockProtectionStatusReg();
    return unlockProtectionBPR();
}

// ---- 080A / SST25PF040C: เคลียร์ BP bits ผ่าน WRSR แล้วยืนยันด้วยการอ่าน STATUS กลับ ----
// ลองแบบ WREN + WRSR ก่อน ถ้าไม่ผ่านลอง EWSR(0x50) + WRSR (SST25 รุ่นเก่าใช้วิธีนี้)
// *** ตรวจ datasheet ว่า WRSR ต้องส่งกี่ไบต์ (1 หรือ 2) ***
bool unlockProtectionStatusReg() {
    for (int attempt = 0; attempt < 2; attempt++) {
        if (attempt == 0) {
            writeEnable();
            if (!(readStatusRegister() & SR_WEL)) continue;   // WEL ไม่ติด -> ลองวิธี EWSR
        } else {
            SPI.beginTransaction(spiSettings);
            digitalWrite(PIN_CS, LOW);
            SPI.transfer(CMD_EWSR);
            digitalWrite(PIN_CS, HIGH);
            SPI.endTransaction();
        }

        SPI.beginTransaction(spiSettings);
        digitalWrite(PIN_CS, LOW);
        SPI.transfer(CMD_WRITE_STATUS);
        SPI.transfer(0x00);
        digitalWrite(PIN_CS, HIGH);
        SPI.endTransaction();
        if (!waitBusyWithProgress(100)) return false;

        if (!(readStatusRegister() & (SR_BP_ALL | SR_BPL))) {
            Serial.println("UNLOCK:OK");
            return true;
        }
    }

    uint8_t sr = readStatusRegister();
    Serial.printf("ERR:UNLOCK_FAILED:SR=%02X\n", sr);
    return false;
}

// ---- ตระกูล ...B: Global Block-Protection Unlock + ยืนยันด้วยการอ่าน BPR ----
bool unlockProtectionBPR() {
    writeEnable();
    if (!(readStatusRegister() & SR_WEL)) {
        Serial.println("ERR:WEL_NOT_SET");
        return false;
    }

    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_GLOBAL_UNLOCK);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();
    if (!waitBusyWithProgress(100)) return false;

    uint8_t n = g_bpr_len;
    if (n > BPR_LEN_MAX) n = BPR_LEN_MAX;
    uint8_t bpr[BPR_LEN_MAX];
    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_READ_BPR);
    for (int i = 0; i < n; i++) bpr[i] = SPI.transfer(0x00);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();

    bool still_locked = false;
    for (int i = 0; i < n; i++) {
        if (bpr[i] != 0x00) still_locked = true;
    }

    if (still_locked) {
        Serial.print("ERR:UNLOCK_FAILED:BPR=");
        for (int i = 0; i < n; i++) Serial.printf("%02X", bpr[i]);
        Serial.println();
        return false;
    }

    Serial.println("UNLOCK:OK");
    return true;
}

bool eraseSector(uint32_t raw_addr, bool quiet) {
    uint32_t aligned_addr = raw_addr & 0xFFFFF000UL;

    writeEnable();

    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_SECTOR_ERASE);
    SPI.transfer((aligned_addr >> 16) & 0xFF);
    SPI.transfer((aligned_addr >> 8) & 0xFF);
    SPI.transfer(aligned_addr & 0xFF);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();

    if (!waitBusyWithProgress(500)) {
        return false;
    }

    if (!quiet) Serial.printf("ERASE:OK:0x%06lX\n", (unsigned long)aligned_addr);
    return true;
}

bool eraseChip() {
    writeEnable();

    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_CHIP_ERASE);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();

    if (!waitBusyWithProgress(5000, 4000)) {
        return false;
    }

    Serial.println("ERASE_CHIP:OK");
    return true;
}

// =========================================================================
// PATTERN GENERATOR
// =========================================================================
uint8_t getPatternByte(uint32_t offset, uint8_t pat_type, uint8_t custom_hex) {
    switch (pat_type) {
        case 0: return 0xFF;
        case 1: return 0x00;
        case 2: return 0xAA;
        case 3: return 0x55;
        case 4: return custom_hex;
        case 5: {
            uint32_t hash = (offset ^ 0x5BF03635UL);
            hash = ((hash ^ (hash >> 16)) * 0x45d9f3bUL);
            hash = ((hash ^ (hash >> 16)) * 0x45d9f3bUL);
            return (hash ^ (hash >> 16)) & 0xFF;
        }
        case 6: return (offset % 2 == 0) ? 0xAA : 0x55;
        case 7: return offset & 0xFF;
        default: return 0xFF;
    }
}

// =========================================================================
// WRITE ENGINE
// =========================================================================
bool writePage(uint32_t addr, uint8_t *data, uint16_t len) {
    writeEnable();

    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_PAGE_PROGRAM);
    SPI.transfer((addr >> 16) & 0xFF);
    SPI.transfer((addr >> 8) & 0xFF);
    SPI.transfer(addr & 0xFF);
    SPI.writeBytes(data, len);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();

    return waitBusyWithProgress(100);
}

bool writePatternRange(uint32_t start_addr, uint32_t len, uint8_t pat_type, uint8_t custom_hex) {
    if (len == 0) { Serial.println("ERR:BAD_RANGE"); return false; }

    uint8_t page_buf[PAGE_SIZE_BYTES];
    uint32_t written = 0;
    int last_pct = -1;

    while (written < len) {
        if (checkStop()) return false;

        uint32_t curr_addr = start_addr + written;
        // ไม่ข้ามขอบ page (กัน wrap กลับหัว page เมื่อ start_addr ไม่ align)
        uint32_t room = PAGE_SIZE_BYTES - (curr_addr & 0xFF);
        uint16_t chunk = (uint16_t)min(room, len - written);

        for (uint16_t i = 0; i < chunk; i++) {
            page_buf[i] = getPatternByte(curr_addr + i, pat_type, custom_hex);
        }

        if (!writePage(curr_addr, page_buf, chunk)) {
            return false;
        }

        written += chunk;
        int pct = (int)(((uint64_t)written * 100) / len);
        if (pct != last_pct) {
            Serial.printf("PROGRESS:%d\n", pct);
            last_pct = pct;
        }
    }

    Serial.println("WRITE_PAT:OK");
    return true;
}

// =========================================================================
// HIGH-SPEED BLOCK VERIFY ENGINE
//   FAIL_ADDR:0xADDR:COUNT:Read=0xXX,Exp=0xYY   (ต่อ 1 page)
// =========================================================================
bool verifyPatternRange(uint32_t start_addr, uint32_t len, uint8_t pat_type, uint8_t custom_hex) {
    if (len == 0) { Serial.println("ERR:BAD_RANGE"); return false; }

    uint32_t err_count = 0, first_fail_addr = 0, verified_bytes = 0;
    int last_pct = -1;

    int32_t  cur_page = -1;
    uint16_t page_cnt = 0;
    uint32_t pf_addr = 0;
    uint8_t  pf_rd = 0, pf_ex = 0;
    auto flushPage = [&]() {
        if (page_cnt) {
            Serial.printf("FAIL_ADDR:0x%06lX:%u:Read=0x%02X,Exp=0x%02X\n",
                          (unsigned long)pf_addr, (unsigned)page_cnt, pf_rd, pf_ex);
            page_cnt = 0;
        }
    };

    memset(tx_buf, 0x00, sizeof(tx_buf));

    while (verified_bytes < len) {
        if (checkStop()) { flushPage(); return false; }

        uint32_t curr_addr = start_addr + verified_bytes;
        uint32_t chunk = min((uint32_t)BLOCK_BUF_SIZE, len - verified_bytes);

        SPI.beginTransaction(spiSettings);
        digitalWrite(PIN_CS, LOW);
        SPI.transfer(CMD_READ_DATA);
        SPI.transfer((curr_addr >> 16) & 0xFF);
        SPI.transfer((curr_addr >> 8) & 0xFF);
        SPI.transfer(curr_addr & 0xFF);
        SPI.transferBytes(tx_buf, rx_buf, chunk);
        digitalWrite(PIN_CS, HIGH);
        SPI.endTransaction();

        for (uint32_t i = 0; i < chunk; i++) {
            uint32_t abs_addr = curr_addr + i;
            uint8_t exp_b = getPatternByte(abs_addr, pat_type, custom_hex);
            if (rx_buf[i] != exp_b) {
                int32_t pg = abs_addr >> 8;
                if (pg != cur_page) { flushPage(); cur_page = pg; }
                if (page_cnt == 0) { pf_addr = abs_addr; pf_rd = rx_buf[i]; pf_ex = exp_b; }
                page_cnt++;
                if (err_count == 0) first_fail_addr = abs_addr;
                err_count++;
            }
        }

        verified_bytes += chunk;
        int pct = (int)(((uint64_t)verified_bytes * 100) / len);
        if (pct != last_pct) {
            Serial.printf("PROGRESS:%d\n", pct);
            last_pct = pct;
        }
    }
    flushPage();

    if (err_count == 0) {
        Serial.println("VERIFY:OK");
        return true;
    }
    Serial.printf("VERIFY:FAIL:%lu:0x%06lX\n", (unsigned long)err_count, (unsigned long)first_fail_addr);
    return false;
}

// =========================================================================
// ALL-PATTERN SWEEP ENGINE
// pattern 4 ใช้ custom = 0xA5 (ต้องตรงกับ SWEEP_CUSTOM_HEX ใน GUI)
// =========================================================================
void runAllPatternSweep(bool is_loop) {
    uint8_t pat_list[] = {0, 1, 2, 3, 4, 5, 6, 7};
    uint8_t custom_vals[] = {0x00, 0x00, 0x00, 0x00, 0xA5, 0x00, 0x00, 0x00};
    uint32_t cycle_cnt = 1;

    uint32_t total_sectors = flash_size_bytes / SECTOR_SIZE_BYTES;

    while (true) {
        Serial.printf("SWEEP_CYCLE_START:%lu\n", (unsigned long)cycle_cnt);

        for (int p = 0; p < 8; p++) {
            uint8_t pat = pat_list[p];
            uint8_t c_val = custom_vals[p];

            Serial.printf("PAT_START:%d\n", pat);

            Serial.println("PHASE:ERASING");
            int last_pct = -1;
            for (uint32_t sec = 0; sec < total_sectors; sec++) {
                if (checkStop()) return;
                uint32_t sec_addr = sec * SECTOR_SIZE_BYTES;
                if (!eraseSector(sec_addr, true)) {
                    if (!g_abort) Serial.println("ERR:SWEEP_ABORT");
                    return;
                }
                int pct = (int)(((uint64_t)(sec + 1) * 100) / total_sectors);
                if (pct != last_pct) {
                    Serial.printf("PROGRESS:%d\n", pct);
                    last_pct = pct;
                }
            }

            Serial.println("PHASE:WRITING");
            if (!writePatternRange(0x000000, flash_size_bytes, pat, c_val)) {
                if (!g_abort) Serial.println("ERR:SWEEP_ABORT");
                return;
            }

            Serial.println("PHASE:VERIFYING");
            if (!verifyPatternRange(0x000000, flash_size_bytes, pat, c_val)) {
                if (g_abort) return;     // STOP ระหว่าง verify -> เลิก sweep จริง
            }

            Serial.printf("PAT_DONE:%d\n", pat);
        }

        Serial.printf("SWEEP_CYCLE_DONE:%lu\n", (unsigned long)cycle_cnt);

        if (!is_loop) break;
        cycle_cnt++;
    }
}

// =========================================================================
// CRC32 (ตรงกับ zlib.crc32 / IEEE 802.3) + BINARY READ
// =========================================================================
static uint32_t crc32_update(uint32_t crc, const uint8_t *p, size_t n) {
    crc = ~crc;
    while (n--) {
        crc ^= *p++;
        for (int k = 0; k < 8; k++) crc = (crc >> 1) ^ (0xEDB88320UL & (0U - (crc & 1U)));
    }
    return ~crc;
}

static void crcRange(uint32_t addr, uint32_t len) {
    uint32_t crc = 0, done = 0;
    memset(tx_buf, 0x00, sizeof(tx_buf));
    while (done < len) {
        if (checkStop()) return;
        uint32_t a = addr + done;
        uint32_t n = min((uint32_t)BLOCK_BUF_SIZE, len - done);
        SPI.beginTransaction(spiSettings);
        digitalWrite(PIN_CS, LOW);
        SPI.transfer(CMD_READ_DATA);
        SPI.transfer((a >> 16) & 0xFF);
        SPI.transfer((a >> 8) & 0xFF);
        SPI.transfer(a & 0xFF);
        SPI.transferBytes(tx_buf, rx_buf, n);
        digitalWrite(PIN_CS, HIGH);
        SPI.endTransaction();
        crc = crc32_update(crc, rx_buf, n);
        done += n;
    }
    Serial.printf("CRC:%08lX\n", (unsigned long)crc);
}

// ตอบ "BIN:<len>\n" ตามด้วยข้อมูลดิบ len ไบต์ (เร็วกว่า hex text 3 เท่า)
static void readBinBlock(uint32_t addr, uint32_t len) {
    memset(tx_buf, 0x00, len);
    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_READ_DATA);
    SPI.transfer((addr >> 16) & 0xFF);
    SPI.transfer((addr >> 8) & 0xFF);
    SPI.transfer(addr & 0xFF);
    SPI.transferBytes(tx_buf, rx_buf, len);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();
    Serial.printf("BIN:%lu\n", (unsigned long)len);
    Serial.write(rx_buf, len);
}

void readDataHex(uint32_t start_addr, uint32_t len) {
    memset(tx_buf, 0x00, len);

    SPI.beginTransaction(spiSettings);
    digitalWrite(PIN_CS, LOW);
    SPI.transfer(CMD_READ_DATA);
    SPI.transfer((start_addr >> 16) & 0xFF);
    SPI.transfer((start_addr >> 8) & 0xFF);
    SPI.transfer(start_addr & 0xFF);
    SPI.transferBytes(tx_buf, rx_buf, len);
    digitalWrite(PIN_CS, HIGH);
    SPI.endTransaction();

    static const char HEXCH[] = "0123456789ABCDEF";
    size_t o = 0;
    memcpy(out_buf, "DATA:", 5);
    o = 5;
    for (uint32_t i = 0; i < len; i++) {
        out_buf[o++] = HEXCH[rx_buf[i] >> 4];
        out_buf[o++] = HEXCH[rx_buf[i] & 0x0F];
        if (i < len - 1) out_buf[o++] = ' ';
    }
    out_buf[o++] = '\n';
    Serial.write((const uint8_t *)out_buf, o);
}

// =========================================================================
// COMMAND PARSER
// =========================================================================
static int splitFields(char *s, char **f, int maxf) {
    int n = 0;
    f[n++] = s;
    for (char *p = s; *p && n < maxf; p++) {
        if (*p == ':') {
            *p = 0;
            f[n++] = p + 1;
        }
    }
    return n;
}

static bool argsOk(char **f, int nf, int need) {
    if (nf < need) return false;
    for (int i = 1; i < need; i++) {
        if (f[i][0] == 0) return false;
    }
    return true;
}

static int hexVal(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

static void handleWriteData(uint32_t addr, const char *hex) {
    size_t hl = strlen(hex);
    if (hl == 0 || (hl & 1) || hl / 2 > BLOCK_BUF_SIZE) {
        Serial.println("ERR:BAD_LEN");
        return;
    }
    uint32_t len = hl / 2;
    for (uint32_t i = 0; i < len; i++) {
        int hi = hexVal(hex[i * 2]);
        int lo = hexVal(hex[i * 2 + 1]);
        if (hi < 0 || lo < 0) {
            Serial.println("ERR:BAD_HEX");
            return;
        }
        wr_buf[i] = (uint8_t)((hi << 4) | lo);
    }
    if (!rangeOk(addr, len)) {
        Serial.println("ERR:BAD_RANGE");
        return;
    }

    // แบ่งตามขอบ page (Page Program จะ wrap กลับหัว page ถ้าข้ามขอบ)
    uint32_t off = 0;
    bool ok = true;
    while (off < len && ok) {
        uint32_t a = addr + off;
        uint16_t n = (uint16_t)min((uint32_t)(PAGE_SIZE_BYTES - (a & 0xFF)), len - off);
        ok = writePage(a, wr_buf + off, n);
        off += n;
    }
    if (ok) Serial.println("WRITE_DATA:OK");
}

// =========================================================================
// WRITE_BIN:0xADDR:LEN\n  + ข้อมูลดิบ LEN ไบต์  ->  WRITE_BIN:OK
// GUI ส่งต่อเนื่องได้ (pipeline) โดยไม่ต้องรอ ack ทีละ chunk (จำกัดไม่เกิน 2 chunk ค้าง
// เพื่อไม่ให้ล้น RX buffer 16384)
// =========================================================================
static bool readExact(uint8_t *dst, uint32_t n, uint32_t timeout_ms) {
    uint32_t got = 0;
    uint32_t t0 = millis();
    while (got < n) {
        int avail = Serial.available();
        if (avail > 0) {
            uint32_t want = (uint32_t)avail;
            if (want > n - got) want = n - got;
            got += (uint32_t)Serial.readBytes(dst + got, want);
            t0 = millis();
        } else if (millis() - t0 > timeout_ms) {
            return false;
        }
    }
    return true;
}

static void handleWriteBin(uint32_t addr, uint32_t len) {
    if (len == 0 || len > BLOCK_BUF_SIZE) { Serial.println("ERR:BAD_LEN"); return; }
    if (!readExact(wr_buf, len, 2000)) { Serial.println("ERR:BIN_TIMEOUT"); return; }
    if (!rangeOk(addr, len)) { Serial.println("ERR:BAD_RANGE"); return; }

    g_poll_stop = false;
    uint32_t off = 0;
    bool ok = true;
    while (off < len && ok) {
        uint32_t a = addr + off;
        uint16_t n = (uint16_t)min((uint32_t)(PAGE_SIZE_BYTES - (a & 0xFF)), len - off);
        ok = writePage(a, wr_buf + off, n);
        off += n;
    }
    g_poll_stop = true;
    if (ok) Serial.println("WRITE_BIN:OK");
}

static void handleCommand(char *line) {
    if (line[0] == 0) return;

    char *f[7];
    int nf = splitFields(line, f, 7);
    const char *cmd = f[0];

    if (strcmp(cmd, "STOP") == 0) return;   // STOP ตอนว่างงาน: ไม่ต้องทำอะไร
    g_abort = false;                        // เริ่มคำสั่งใหม่ = เคลียร์ flag

    if (strcmp(cmd, "READ_ID") == 0) {
        SPI.beginTransaction(spiSettings);
        digitalWrite(PIN_CS, LOW);
        SPI.transfer(CMD_READ_ID);
        uint8_t mfg = SPI.transfer(0x00);
        uint8_t type = SPI.transfer(0x00);
        uint8_t cap = SPI.transfer(0x00);
        digitalWrite(PIN_CS, HIGH);
        SPI.endTransaction();

        g_bp_unlock_mode = false;
        g_is_sst25 = false;
        if (mfg == 0xBF && (type == 0x25 || type == 0x26) && cap == 0x6E) {
            // SST25PF040C: 4 Mbit = 512 KB, ปลดล็อกด้วย WRSR, ไม่มี Config Register
            flash_size_bytes = 0x80000;
            g_bp_unlock_mode = true;
            g_is_sst25 = true;
        } else if (mfg == 0xBF && type == 0x26) {
            switch (cap) {
                case 0x12: flash_size_bytes = 0x40000;
                           g_bp_unlock_mode = true;
                           break;
                case 0x14: flash_size_bytes = 0x80000;
                           g_bp_unlock_mode = true;
                           break;
                case 0x18: flash_size_bytes = 0x100000;
                           g_bp_unlock_mode = true;
                           break;
                case 0x40: flash_size_bytes = 0x100000; break;
                case 0x41: flash_size_bytes = 0x200000; break;
                case 0x42: flash_size_bytes = 0x400000; break;
                case 0x43: flash_size_bytes = 0x800000; break;
                default: break;
            }
            g_bpr_len = bprLenForCap(cap);
        } else if (mfg == 0xBF && type == 0x25 && cap == 0x4B) {
            // SST25VF064C: 64 Mbit = 8 MB
            flash_size_bytes = 0x800000;
            g_bp_unlock_mode = true;
            g_is_sst25 = true;
        }
        Serial.printf("ID:%02X %02X %02X\n", mfg, type, cap);

    } else if (strcmp(cmd, "SET_CAPACITY") == 0) {
        if (!argsOk(f, nf, 2)) { Serial.println("CAPACITY:ERR"); return; }
        uint32_t cap_bytes = strtoul(f[1], NULL, 16);
        if (cap_bytes >= 0x80000 && cap_bytes <= 0x800000) {
            flash_size_bytes = cap_bytes;
            Serial.println("CAPACITY:OK");
        } else {
            Serial.println("CAPACITY:ERR");
        }

    } else if (strcmp(cmd, "UNLOCK") == 0) {
        unlockProtection();

    } else if (strcmp(cmd, "READ_REGS") == 0) {
        uint8_t sr = readStatusRegister();
        if (g_is_sst25) {
            Serial.printf("REGS:%02X:NA\n", sr);   // SST25 ไม่มี Config Register
        } else {
            uint8_t cr = readConfigRegister();
            Serial.printf("REGS:%02X:%02X\n", sr, cr);
        }

    } else if (strcmp(cmd, "SET_FREQ") == 0) {
        if (!argsOk(f, nf, 2)) { Serial.println("FREQ:ERR"); return; }
        uint32_t freq_mhz = strtoul(f[1], NULL, 10);
        if (freq_mhz > 0 && freq_mhz <= 80) {
            updateSpiSettings(freq_mhz * 1000000UL);
            Serial.println("FREQ:OK");
        } else {
            Serial.println("FREQ:ERR");
        }

    } else if (strcmp(cmd, "ERASE") == 0) {
        if (!argsOk(f, nf, 2)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        if (addr >= flash_size_bytes) { Serial.println("ERR:BAD_RANGE"); return; }
        eraseSector(addr);

    } else if (strcmp(cmd, "ERASE_CHIP") == 0) {
        eraseChip();

    } else if (strcmp(cmd, "READ") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        uint32_t len = strtoul(f[2], NULL, 10);
        if (!rangeOk(addr, len) || len > BLOCK_BUF_SIZE) { Serial.println("ERR:BAD_RANGE"); return; }
        readDataHex(addr, len);

    } else if (strcmp(cmd, "VERSION") == 0) {
        Serial.println("VERSION:3:CRC,READ_BIN,WRITE_BIN");

    } else if (strcmp(cmd, "WRITE_BIN") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        uint32_t len = strtoul(f[2], NULL, 10);
        handleWriteBin(addr, len);

    } else if (strcmp(cmd, "READ_BIN") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        uint32_t len = strtoul(f[2], NULL, 10);
        if (!rangeOk(addr, len) || len > BLOCK_BUF_SIZE) { Serial.println("ERR:BAD_RANGE"); return; }
        readBinBlock(addr, len);

    } else if (strcmp(cmd, "CRC") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        uint32_t len = strtoul(f[2], NULL, 10);
        if (!rangeOk(addr, len)) { Serial.println("ERR:BAD_RANGE"); return; }
        crcRange(addr, len);

    } else if (strcmp(cmd, "WRITE_PAT") == 0) {
        if (!argsOk(f, nf, 5)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        uint32_t len = strtoul(f[2], NULL, 10);
        uint32_t pat = strtoul(f[3], NULL, 10);
        uint8_t c_val = (uint8_t)strtoul(f[4], NULL, 16);
        if (pat > 7) { Serial.println("ERR:BAD_PATTERN"); return; }
        if (!rangeOk(addr, len)) { Serial.println("ERR:BAD_RANGE"); return; }
        writePatternRange(addr, len, (uint8_t)pat, c_val);

    } else if (strcmp(cmd, "WRITE_FULL_PAT") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t pat = strtoul(f[1], NULL, 10);
        uint8_t c_val = (uint8_t)strtoul(f[2], NULL, 16);
        if (pat > 7) { Serial.println("ERR:BAD_PATTERN"); return; }
        writePatternRange(0x000000, flash_size_bytes, (uint8_t)pat, c_val);

    } else if (strcmp(cmd, "WRITE_DATA") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        handleWriteData(addr, f[2]);

    } else if (strcmp(cmd, "VERIFY") == 0) {
        if (!argsOk(f, nf, 5)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t addr = strtoul(f[1], NULL, 16);
        uint32_t len = strtoul(f[2], NULL, 10);
        uint32_t pat = strtoul(f[3], NULL, 10);
        uint8_t c_val = (uint8_t)strtoul(f[4], NULL, 16);
        if (pat > 7) { Serial.println("ERR:BAD_PATTERN"); return; }
        if (!rangeOk(addr, len)) { Serial.println("ERR:BAD_RANGE"); return; }
        verifyPatternRange(addr, len, (uint8_t)pat, c_val);

    } else if (strcmp(cmd, "VERIFY_FULL_PAT") == 0) {
        if (!argsOk(f, nf, 3)) { Serial.println("ERR:BAD_ARGS"); return; }
        uint32_t pat = strtoul(f[1], NULL, 10);
        uint8_t c_val = (uint8_t)strtoul(f[2], NULL, 16);
        if (pat > 7) { Serial.println("ERR:BAD_PATTERN"); return; }
        verifyPatternRange(0x000000, flash_size_bytes, (uint8_t)pat, c_val);

    } else if (strcmp(cmd, "ALL_PAT_START") == 0) {
        if (!argsOk(f, nf, 2)) { Serial.println("ERR:BAD_ARGS"); return; }
        bool is_loop = strtoul(f[1], NULL, 10) == 1;
        runAllPatternSweep(is_loop);

    } else {
        Serial.println("ERR:UNKNOWN_CMD");
    }
}

// =========================================================================
// SETUP & MAIN LOOP
// =========================================================================
void setup() {
    Serial.setRxBufferSize(16384);   // ต้องเรียกก่อน begin() — รองรับ WRITE_DATA บรรทัดยาว ~2KB+
    Serial.begin(BAUD_RATE);

    pinMode(PIN_CS, OUTPUT);
    digitalWrite(PIN_CS, HIGH);

    pinMode(PIN_WP, OUTPUT);
    digitalWrite(PIN_WP, HIGH);

    pinMode(PIN_HOLD, OUTPUT);
    digitalWrite(PIN_HOLD, HIGH);

    SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_CS);
    updateSpiSettings(10000000);
}

void loop() {
    if (pollLine()) {
        handleCommand(line_buf);
        line_len = 0;
    }
}