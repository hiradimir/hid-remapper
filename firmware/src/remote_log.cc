// BL-39: Wi-Fi (UDP) 経由のリモートログ送信
//
// 構成:
//   - リングバッファ (IRQ マスク付き spin lock 保護) に全コンテキストから行単位で追記
//   - メインループの remote_log_task() が Wi-Fi 接続 (非同期) と UDP フラッシュを担当
//   - CYW43 (BLE と共有) のため、UDP 操作は cyw43_arch_lwip_begin/end で包む
//   - バッファ溢れ時は Drop-Oldest (最古破棄) — 不変条件 3 と同型の保全方針
//
// 注意:
//   - BLE (btstack) の cyw43_arch_init() は ble_hid_init() 側で 1 回だけ行うため、
//     ここでは再初期化しない
//   - lwIP は NO_SYS=1 (pico_cyw43_arch_lwip_threadsafe_background) のため、
//     lwIP API 呼び出しはメインループから cyw43_arch_lwip_begin/end を介して行う
#include "remote_log.h"
#include "hci.h"  // 【2026-11-13】hci_can_send_command_packet_now() の観測用
#include "remapper.h"

#if ENABLE_REMOTE_LOG

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include <pico/cyw43_arch.h>
#include <pico/stdio.h>
#include <pico/time.h>
extern "C" {
#include <hardware/sync/spin_lock.h>
// 【2026-11-16】リセット理由の記録用 (vreg_and_chip_reset_hw->chip_reset)
#include <hardware/structs/vreg_and_chip_reset.h>
#include <hardware/watchdog.h>
}
#include <lwip/pbuf.h>
#include <lwip/udp.h>
#include <lwip/ip_addr.h>
#include <lwip/ip4_addr.h>
#include <lwip/inet.h>
#include <lwip/netif.h>
#include <lwip/dhcp.h>
#include <lwip/etharp.h>
#if __has_include("remote_log_net.h")
#include "remote_log_net.h"
#else
#error "ENABLE_REMOTE_LOG requires src/remote_log_net.h (copy remote_log_net.h.example)"
#endif

#include "build_id.h"
#include "oled.h"
#include "ble_hid.h"

#ifndef RLOG_WIFI_COUNTRY
#define RLOG_WIFI_COUNTRY 0
#endif

#ifndef RLOG_PING_INTERVAL_MS
#define RLOG_PING_INTERVAL_MS 5000
#endif

#ifndef RLOG_CONNECT_RETRY_MS
#define RLOG_CONNECT_RETRY_MS 30000
#endif

#ifndef RLOG_FLUSH_INTERVAL_MS
#define RLOG_FLUSH_INTERVAL_MS 20
#endif

// BLE ヘルス観測 (BL-43/45 ウェッジ用)
#ifndef RLOG_BLE_HB_MS
// 【2026-11-13】5 秒に短縮。膠着の前後を細かく見たい行なので、
// ALIVE より優先して高頻度にする (ルディの提案)
#define RLOG_BLE_HB_MS 5000 // BLE ヘルス行の周期 (変化が無ければ接続中のみ)
#endif
#ifndef RLOG_ALIVE_MS
// 【2026-11-13】5 秒 → 30 秒。RSSI などの緩やかな指標しか載っていないため、
// 通信量を HB に回す
#define RLOG_ALIVE_MS 30000
#endif
#ifndef RLOG_BLE_STALL_MS
// 通知がこれだけ途絶えたら「停止」とみなす。5 秒だと「マウスが一瞬止まった」を
// 取り逃すため 2 秒に短縮 (2026-10-26)。判定は「入力が来たのに送れていない」ときだけ
// 立ち、入力自体が 2 秒途絶えたら取り下げるので無操作の誤検知はしない
#define RLOG_BLE_STALL_MS 2000
#endif

#ifndef RLOG_DATAGRAM_MAX
#define RLOG_DATAGRAM_MAX 512
#endif

// --- 静的 IP (任意; この 3 つが揃ったときだけ DHCP を停止して静的にする) ---
#ifndef RLOG_STATIC_IP
#define RLOG_STATIC_IP ""
#endif
#ifndef RLOG_STATIC_GATEWAY
#define RLOG_STATIC_GATEWAY ""
#endif
#ifndef RLOG_STATIC_NETMASK
#define RLOG_STATIC_NETMASK ""
#endif

// 1 でリングから排水した行を stdio (UART) にもミラーする (ベンチ bring-up 用)。
// メインループの排水時にのみ出すので、BLE リアルタイム経路に printf は発生しない
#ifndef RLOG_STDIO_MIRROR
#define RLOG_STDIO_MIRROR 0
#endif

// リングサイズ (バイト)。remote_log_net.h から上書き可。RAM を静的配列として消費する
#ifndef RLOG_RING_SIZE
#define RLOG_RING_SIZE 16384
#endif
// 【2026-11-13】1 行の上限。HB 行が 257 文字に育って 256 で切れ、
// 末尾の ccmd= が欠けていた。データグラム上限 512 - プレフィックス 16 = 496 に
// 収まる範囲で広げる
#define RLOG_LINE_MAX 384

// データグラム先頭に付ける "#<seq> " プレフィックスの最大長 (余裕含む 16 バイト)。
// 抽出側は RLOG_DATAGRAM_MAX からこの分を引いた長さを上限とする
#define RLOG_SEQ_PREFIX_MAX 16

// ACK ベース簡易再送 (stop-and-wait)。RLOG_ACK_ENABLE=0 で機構ごと無効 (投げっぱなし)。
// Receiver から ACK が 1 度も返らない環境 (nc -lu 等) では RLOG_ACK_GIVEUP_MS 経過で
// 自動的に投げっぱなしにフォールバックする (--no-ack 運用で止まらない)
#ifndef RLOG_ACK_ENABLE
#define RLOG_ACK_ENABLE 1
#endif
#ifndef RLOG_ACK_TIMEOUT_MS
// ACK 待ちの再送間隔。実測で AP (Mac のインターネット共有) の RTT が 400ms 超に
// なることがあり、500ms では正常な ACK を取りこぼして再送 (rtx) が積み上がった。
// 1.2 秒に広げ、実測 RTT は BLE-HB の rtt=/rmax= で監視する
#define RLOG_ACK_TIMEOUT_MS 1200
#endif
#ifndef RLOG_ACK_GIVEUP_MS
#define RLOG_ACK_GIVEUP_MS 60000 // 開通後これだけ ACK が 1 度も返らなければ fire&forget へ。
// 実機で「Pico 起動 → 数十秒後に listener 起動」の運用があり、短いと giveup 時点で
// 起動〜開通の履歴 (seq 1..N) が送り直されないまま消える。60 秒にすればリング保持分
// (16KB ≒ 100 行) が再送で復元される。後から ACK が届けば ACK モードへ自動復帰する
#endif

// ---------------------------------------------------------------------------
// 状態
// ---------------------------------------------------------------------------

enum {
    WIFI_IDLE,       // 設定なし or 初期化待ち
    WIFI_CONNECTING, // 接続試行中
    WIFI_JOINED,     // IP 取得済み・UDP 送信可能
    // 【2026-12-06】ユーザーが `wifi off` で明示的に止めた状態。
    // 消費電流を測るため、またバッテリー運用でログを切りたいとき用。
    // IDLE と違い、自動で再接続しない (resume するまで完全停止)
    WIFI_USER_OFF,
};

enum {
    UDP_CLOSED,
    UDP_OPENED,
};

static spin_lock_t *rl_lock = nullptr; // IRQ マスク付きロック (任意コンテキストの追記を保護)
static volatile bool rl_cs_ready = false;

static uint8_t rl_ring[RLOG_RING_SIZE];
// 絶対カーソル (リング位置は abs % RLOG_RING_SIZE)。u64 なので数値比較で
// 前後関係・巻き戻し判定ができる
static volatile uint64_t rl_tail_abs = 0;   // 追記位置 (完結行のみ一括で書かれる)
static volatile uint64_t rl_head_abs = 0;   // 送信カーソル (udp_send 成功時のみ前進)
static volatile uint64_t rl_mirror_abs = 0; // UART ミラー用カーソル (RLOG_STDIO_MIRROR 時前進)

static volatile uint32_t rl_drops = 0;      // Drop-Oldest による破棄行数
static volatile uint32_t rl_datagrams = 0;  // UDP 送信成功数
static volatile uint32_t rl_send_errors = 0;
// 【2026-11-07】膠着時の切り分け用: 最後に UDP を送った時刻と最後の RSSI。
// 「CANSEND が来ない瞬間に Wi-Fi 送信が重なっていたか」を見る
static volatile uint64_t rl_last_tx_us = 0;
static volatile int32_t rl_last_rssi = -127;
static volatile uint32_t rl_seq = 0;      // 送信済みデータグラム通番 (送信成功ごとに +1)
static volatile uint32_t reconnect_count = 0; // WIFI LOST 検出回数 (BADAUTH 頻度の指標)
static int rl_last_err = 0; // 直近の udp_send エラーコード (err_t: -1=ERR_MEM -3=ERR_TIMEOUT -4=ERR_RTE)
static int rl_target_arp_state = -1; // 宛先 ARP 状態: -1=未調査 1=解決 2=未解決 (変化時のみ報告)
static volatile uint32_t rl_last_ack = 0; // 受信 "ACK <seq>" の最終値 (未達 = seq - ack で読む)
static volatile uint32_t ack_rtt_last_ms = 0; // 直近 ACK の往復時間
static volatile uint32_t ack_rtt_max_ms = 0;  // HB 区間内の最大往復時間
static volatile uint32_t inflight_seq = 0; // 送信中 (未 ACK) の seq、0 = なし (stop-and-wait)
static volatile uint64_t inflight_end_abs = 0; // inflight 行の終端リング位置 (送信成功時の cend)
static uint64_t inflight_sent_us = 0;          // inflight の送信 (または最終再送) 時刻
static uint64_t first_send_us = 0;             // ACK 検証の起点 (最初の成功送信時刻)
static volatile uint32_t rtx_count = 0;        // 再送回数 (ALIVE の rtx=)
static volatile bool ack_mode_off = false;     // ACK が返らない環境の fire&forget フォールバック

static uint32_t count_ingest = 0;  // main ループ: read_report で拾ったレポート数
static uint32_t count_forward = 0; // main ループ: 転送 (kyouhan) 実行数
static uint32_t loop_count = 0;        // main ループの周回数 (ループ速度の観測用)
static uint64_t last_loop_us = 0;      // 直近のループ時刻
static uint32_t loop_gap_max_us = 0;   // ループ間隔の最大値 (ファーム側スタックの検出)
static uint64_t last_ingest_us = 0;          // 直近の入力時刻
static uint64_t ingest_window_start_us = 0;  // 直近 HB の時刻 (区間外のギャップを除外)
static uint32_t tx_max_ms = 0;               // 区間内で観測した送信経過時間の最大
static uint64_t last_ihgap_us = 0;           // IHGAP の連発抑止
static bool ble_recent_input = false;        // 直近 2 秒に入力があったか
static uint32_t in_per_sec_mark = 0;         // 1 秒判定用の入力数
static uint32_t mouse_ingest_count = 0;      // マウス入力の累計
static uint64_t dense_until_us = 0;          // 連続操作中とみなす期限
static uint64_t last_shgap_us = 0;           // SENDGAP の連発抑止
static uint32_t ingest_gap_max_us = 0;       // 入力レポート間隔の最大値 (途切れ検出)
// マウスだけの入力間隔 (キーボードの打鍵間隔を「穴」と誤認しないため)
static uint64_t last_mouse_ingest_us = 0;
static uint32_t mouse_gap_max_us = 0;

static int wifi_state = WIFI_IDLE;
static int udp_state = UDP_CLOSED;
static struct udp_pcb *rl_pcb = nullptr;
static ip_addr_t rl_target_addr;
static bool rl_target_valid = false;

static bool rl_static_valid = false;
static ip_addr_t rl_static_ip;
static ip_addr_t rl_static_gw;
static ip_addr_t rl_static_nm;

static uint64_t next_task_us = 0;       // タスク内部スロットリング
static uint64_t next_connect_attempt_us = 0;
static uint64_t connect_started_us = 0;
// NONET/FAIL (一過性) の短いバックオフ用カウンタ。JOINED で 0 に戻す
static uint8_t rl_quick_retry = 0;
static uint64_t next_ping_us = 0;

#define RLOG_CONNECT_TIMEOUT_MS 45000 // 接続試行の滞留検知 (BADAUTH等のイベント無し滞留含む)

// ログに出す SSID のマスク。ログは実機検証の証跡として外部に残るため、先頭 6 文字だけ
// 残して以降を伏せる (伏字は固定 5 個なので元の長さも漏らさない)。
// 戻り値は静的バッファ。1 つの printf に複数回渡さないこと
static const char* rlog_ssid_masked(void) {
    static char buf[16];
    size_t n = 0;
    while (n < 6 && RLOG_WIFI_SSID[n] != '\0') {
        buf[n] = RLOG_WIFI_SSID[n];
        n++;
    }
    if (RLOG_WIFI_SSID[n] == '\0') {
        buf[n] = '\0'; // 6 文字以下はそのまま (伏せる余地がない)
    } else {
        memcpy(buf + n, "*****", 5);
        buf[n + 5] = '\0';
    }
    return buf;
}

// ---------------------------------------------------------------------------
// リングバッファ (IRQ マスク付き spin lock 保護 — 任意コンテキストからの追記に対応)
// ---------------------------------------------------------------------------

static inline uint32_t rl_enter(void) {
    return spin_lock_blocking(rl_lock); // IRQ 禁止 + spin lock 取得
}

static inline void rl_exit(uint32_t save) {
    spin_unlock(rl_lock, save); // IRQ 状態を復元
}

static size_t ring_free_locked(void) {
    uint64_t used = rl_tail_abs - rl_head_abs;
    return (size_t) (RLOG_RING_SIZE - 1 - used);
}

// 最も古い行 ('\n' まで) を破棄する。行末が見つからない場合は全消去。
// 捨てた領域を指していたミラーカーソルは送信位置まで揃える (捨て領域の再表示防止)
static void ring_drop_oldest_line_locked(void) {
    bool found_nl = false;
    for (uint64_t i = rl_head_abs; i != rl_tail_abs; i++) {
        if (rl_ring[i % RLOG_RING_SIZE] == '\n') {
            rl_head_abs = i + 1;
            found_nl = true;
            break;
        }
    }
    if (!found_nl) {
        // 行末なし → 溜まっている内容はすべて破棄
        rl_head_abs = rl_tail_abs;
    }
    if (rl_mirror_abs < rl_head_abs) {
        rl_mirror_abs = rl_head_abs;
    }
}

static void ring_write_locked(const uint8_t *data, size_t len) {
    for (size_t j = 0; j < len; j++) {
        rl_ring[rl_tail_abs % RLOG_RING_SIZE] = data[j];
        rl_tail_abs++;
    }
}

// ---------------------------------------------------------------------------
// 公開 API (任意コンテキストから呼ばれるのは remote_log_eventf のみ)
// ---------------------------------------------------------------------------

void remote_log_eventf(const char *fmt, ...) {
    if (!rl_cs_ready) return;

    char line[RLOG_LINE_MAX];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    if (n <= 0) return;
    size_t len = (size_t) n;
    if (len >= sizeof(line)) len = sizeof(line) - 1;
    line[len++] = '\n';
    if (len >= RLOG_RING_SIZE) return;

    uint32_t save = rl_enter();
    while (ring_free_locked() < len) {
        ring_drop_oldest_line_locked();
        rl_drops++;
    }
    ring_write_locked((const uint8_t *) line, len);
    rl_exit(save);
}

void remote_log_count_ingest(void) {
    // 入力レポートの「間隔の最大値」を取る。5 秒平均の in= では見えない
    // 数百 ms の飛び (マウスのかくつき) を拾うため。main ループからのみ呼ばれる
    uint64_t now = time_us_64();
    // 直前の入力が HB 区間より前なら、そのギャップは「放置明け」であって
    // かくつきではないので数えない (2026-10-27: 円を描いても gmax が数秒に
    // なっていた原因がこれ)
    if (last_ingest_us != 0 && last_ingest_us >= ingest_window_start_us) {
        uint32_t gap = (uint32_t) (now - last_ingest_us);
        if (gap > ingest_gap_max_us) {
            ingest_gap_max_us = gap;
        }
    }
    // マウスの入力間隔だけを「穴」として扱う (キーボードの打鍵間隔は穴ではない)
    if (last_ingest_protocol == 2 && last_mouse_ingest_us != 0) {
        uint32_t mgap = (uint32_t) (now - last_mouse_ingest_us);
        // 5 秒以上の空白は「使っていない」時間なので穴として数えない
        // (放置後の最初の 1 レポートで gmax が数百分に跳ねるのを防ぐ)
        if (mgap < 5000000u && mgap > mouse_gap_max_us) {
            mouse_gap_max_us = mgap;
        }
        if (mgap >= 100000u && mgap < 5000000u && now < dense_until_us && (now - last_ihgap_us) >= 1000000ULL) {
            last_ihgap_us = now;
            remote_log_eventf("BT IHGAP ms=%u", (unsigned) (mgap / 1000u));
        }
    }
    if (last_ingest_protocol == 2) {
        last_mouse_ingest_us = now;
        mouse_ingest_count++;
    }
    last_ingest_us = now;
    count_ingest++;
}
void remote_log_count_forward(void) { count_forward++; }

// 【2026-11-07】膠着時の切り分け用 (CANSEND-TO の付加情報)
uint32_t remote_log_tx_age_ms(void) {
    if (rl_last_tx_us == 0) return 0xFFFFFFFFu;
    return (uint32_t) ((time_us_64() - rl_last_tx_us) / 1000ULL);
}

int remote_log_last_rssi(void) { return (int) rl_last_rssi; }

// 【2026-11-12】寿命仮説の切り分け用。ヒープ使用量 (新lib の malloc 統計)
#include <malloc.h>
uint32_t remote_log_heap_used(void) {
    struct mallinfo mi = mallinfo();
    return (uint32_t) mi.uordblks;
}

// 【2026-11-12】RP2040 内蔵温度センサ (ADC4)。熱で無線部が劣化する仮説の判定用。
// 15 秒に 1 回しか呼ばないので、初回だけ ADC を初期化する
#include "hardware/adc.h"
int remote_log_chip_temp_c(void) {
    static bool adc_ready = false;
    if (!adc_ready) {
        adc_init();
        adc_set_temp_sensor_enabled(true);
        adc_ready = true;
    }
    adc_select_input(4);
    uint16_t raw = adc_read();
    float v = (float) raw * 3.3f / 4096.0f;
    float t = 27.0f - (v - 0.706f) / 0.001721f;
    return (int) (t + (t >= 0.0f ? 0.5f : -0.5f));
}

void remote_log_count_loop(void) {
    // ループ間隔の最大値を取る。ここが跳ねれば「ファームが止まった」ので、
    // 入力の空白 (gmax) が USB 側かファーム側かを切り分けられる
    uint64_t now = time_us_64();
    if (last_loop_us != 0) {
        uint32_t gap = (uint32_t) (now - last_loop_us);
        if (gap > loop_gap_max_us) {
            loop_gap_max_us = gap;
        }
    }
    last_loop_us = now;
    loop_count++;
}

// ---------------------------------------------------------------------------
// UDP フラッシュ (メインループのみ)
// ---------------------------------------------------------------------------

// 行境界 ('\n') 単位でリングから 1 区間取り出す。成功時 *out_end_abs に新カーソル。
// 追記側は常に完結行のみ書くため、通常は最初の '\n' で確実に terminate する
// (max_bytes 到達や未完行はデータ異常時の保険として扱う)。何も取り出せないとき 0
static size_t ring_extract_line_locked(uint64_t from_abs, uint8_t *chunk, size_t max_bytes,
                                       uint64_t *out_end_abs) {
    *out_end_abs = from_abs;
    if (from_abs >= rl_tail_abs) return 0;
    size_t len = 0;
    while (len < max_bytes) {
        uint64_t p = from_abs + len;
        if (p >= rl_tail_abs) {
            // 未完の行で終端 → 行末を待つ (前進させない)
            return 0;
        }
        uint8_t c = rl_ring[p % RLOG_RING_SIZE];
        chunk[len++] = c;
        if (c == '\n') {
            *out_end_abs = from_abs + len;
            return len;
        }
    }
    // max_bytes に達しても '\n' なし (異常データ保険) → 詰まり防止のため切って前進
    *out_end_abs = from_abs + len;
    return len;
}

static void udp_flush_pending(void);

// イベント行の先頭に載せる uptime (秒)。起動から開通までの時間が追える
static unsigned rlog_upt_s(void) {
    return (unsigned) (time_us_64() / 1000000ULL);
}

// 行 (プレフィックス無しの純行) を "#<seq> " を付けて 1 データグラムで送る。
// lwIP 呼び出し (alloc/free を含む) は async_context ロック内で必須
// (RX 側は async helper の IRQ 文脈で同じ mem プールを使うため)。
// 呼び出し元はメインループのみ
static err_t rl_udp_send_seq(uint32_t seq, const uint8_t *line, size_t len) {
    char prefix[RLOG_SEQ_PREFIX_MAX];
    int plen = snprintf(prefix, sizeof(prefix), "#%u ", (unsigned) seq);
    size_t pl = (plen > 0 && (size_t) plen < sizeof(prefix)) ? (size_t) plen : 0;
    size_t total = pl + len;
    if (total > RLOG_DATAGRAM_MAX) { // 異常データ保険: 総長はデータグラム上限内に切る
        len = RLOG_DATAGRAM_MAX - pl;
        total = RLOG_DATAGRAM_MAX;
    }
    err_t ret = ERR_MEM;
    cyw43_arch_lwip_begin();
    struct pbuf *p = pbuf_alloc(PBUF_TRANSPORT, (u16_t) total, PBUF_RAM);
    if (p != nullptr) {
        memcpy(p->payload, prefix, pl);
        memcpy((uint8_t *) p->payload + pl, line, len);
        ret = udp_send(rl_pcb, p);
        pbuf_free(p);
    }
    cyw43_arch_lwip_end();
    return ret;
}

// 送信エラーの記録。se (rl_send_errors) が 0 から非 0 に変わった瞬間、または
// エラーコードが前回と変わったときにだけ 1 行イベントを出す (イベント乱発を防ぐ)。
// メインループ経路からのみ呼ぶ (イベント行はリング経由なのでリアルタイム経路非経由)
static void rl_send_err_done(err_t err) {
    bool first = (rl_send_errors == 0);
    bool changed = ((int) err != rl_last_err);
    rl_last_err = (int) err;
    rl_send_errors++;
    if (first) {
        remote_log_eventf("RLOG send error first err=%d se=%u",
                          (int) err, (unsigned) rl_send_errors);
    } else if (changed) {
        remote_log_eventf("RLOG send error err=%d se=%u",
                          (int) err, (unsigned) rl_send_errors);
    }
}

// UDP フラッシュ + UART ミラー排水 (メインループ・20ms 間隔)。
//
// カーソルの整合:
//   - 送信カーソル (rl_head_abs) は UDP 未開通・送信失敗・pbuf 確保失敗のとき
//     一切前進しない → 開通後にバックログがまとめて送られる
//   - stop-and-wait (RLOG_ACK_ENABLE): 送信成功後もカーソルは前進させず
//     inflight_seq を設定して ACK を待つ。ACK 済み (rl_last_ack >= inflight_seq)
//     で初めて前進する。タイムアウトで同じ行を同じ seq で再送するため、
//     ネットワークで落ちた datagram はリングに残り続ける
//   - ACK が返らない環境は RLOG_ACK_GIVEUP_MS 経過で ack_mode_off = true に落ち、
//     以降は従来通り送信成功で即前進する (--no-ack 運用で停止しない)
//   - ミラーカーソル (rl_mirror_abs) は UDP 状態と無関係に前進する (起動直後の
//     行が UART に残る)。Drop-Oldest で捨てられた領域は
//     ring_drop_oldest_line_locked() がミラーカーソルを揃えることで二重表示を防ぐ
//   - 送信カーソルとミラーカーソルでそれぞれ 1 ティック 1 チャンクまで
//     (バックログ大量時も 20ms 間隔のレート制限が維持される)
static void udp_flush_pending(void) {
#if RLOG_STDIO_MIRROR
    {
        uint8_t mchunk[RLOG_DATAGRAM_MAX];
        uint64_t mend = 0;
        size_t mlen = 0;
        uint32_t save = rl_enter();
        // リングを 1 周以上取り残していたら送信位置まで飛ばす (捨て領域の再表示防止)
        if (rl_mirror_abs + RLOG_RING_SIZE <= rl_head_abs) {
            rl_mirror_abs = rl_head_abs;
        }
        mlen = ring_extract_line_locked(rl_mirror_abs, mchunk, sizeof(mchunk), &mend);
        if (mlen > 0) {
            rl_mirror_abs = mend;
        }
        rl_exit(save);
        if (mlen > 0) {
            printf("%.*s", (int) mlen, (const char *) mchunk);
            stdio_flush();
        }
    }
#endif

#if RLOG_ACK_ENABLE
    // (0) ACK 自動復帰: fire&forget に落ちていても後から ACK が届くことがある
    // (Pico 起動後に listener を起動する運用) → ACK モードへ戻す
    if (ack_mode_off && rl_last_ack != 0) {
        ack_mode_off = false;
        remote_log_eventf("RLOG ACK enable t=%us (ack=%u)", rlog_upt_s(),
                          (unsigned) rl_last_ack);
    }
    if (!ack_mode_off) {
        // (1) ACK 到着: inflight が ACK 済みなら、ここで初めて送信カーソルを前進させる
        if (inflight_seq != 0 && rl_last_ack >= inflight_seq) {
            uint32_t save = rl_enter();
            if (rl_head_abs < inflight_end_abs) {
                rl_head_abs = inflight_end_abs;
            }
            rl_exit(save);
            inflight_seq = 0;
        }
        // (2) フォールバック: ACK が 1 度も返らないまま GIVEUP 経過 → fire&forget へ
        if (first_send_us != 0 && rl_last_ack == 0 &&
            (time_us_64() - first_send_us) >= RLOG_ACK_GIVEUP_MS * 1000ULL) {
            ack_mode_off = true;
            if (inflight_seq != 0) {
                // 待っていた行は最低 1 回は送信済み → 投げっぱなしに切り替えて解放
                uint32_t save = rl_enter();
                if (rl_head_abs < inflight_end_abs) {
                    rl_head_abs = inflight_end_abs;
                }
                rl_exit(save);
                inflight_seq = 0;
            }
            remote_log_eventf("RLOG ACK disable t=%us (no ack in %us) -> fire-forget",
                              rlog_upt_s(), (unsigned) (RLOG_ACK_GIVEUP_MS / 1000));
        }
    }
#endif

    // (3) inflight 未解決: ACK 待ち or 再送
    if (inflight_seq != 0) {
#if RLOG_ACK_ENABLE
        uint64_t elapsed = time_us_64() - inflight_sent_us;
        if (!ack_mode_off && elapsed < RLOG_ACK_TIMEOUT_MS * 1000ULL) {
            return; // ACK 待ち (次ティックも待つ)
        }
#endif
        if (inflight_end_abs <= rl_head_abs) {
            // 待機中に Drop-Oldest で行が破棄された → 諦めて次の行へ
            inflight_seq = 0;
            return;
        }
        // 同じ行を同じ seq で再送 (カーソルは動かさない)
        uint8_t rchunk[RLOG_DATAGRAM_MAX - RLOG_SEQ_PREFIX_MAX];
        uint64_t rcend = 0;
        size_t rlen = 0;
        uint32_t save = rl_enter();
        rlen = ring_extract_line_locked(rl_head_abs, rchunk, sizeof(rchunk), &rcend);
        rl_exit(save);
        if (rlen == 0) { // 行が消えた (異常) → 解放して次へ
            inflight_seq = 0;
            return;
        }
        err_t err = rl_udp_send_seq(inflight_seq, rchunk, rlen);
        if (err == ERR_OK) {
            rl_datagrams++;
            rl_last_tx_us = time_us_64();
            inflight_sent_us = time_us_64();
            rtx_count++;
            return;
        }
        rl_send_err_done(err); // 再送失敗: 次ティックで再試行
        return;
    }

    // (4) 新規行の送信: 直前に inflight が未解決でないときのみ到達する
    if (udp_state != UDP_OPENED || rl_pcb == nullptr) {
        return; // 未開通: 送信カーソルはそのまま (この区間は後でまとめて送る)
    }

    // 送信カーソルから行境界までを取り出す (前進はまだしない)。
    // プレフィックスは rl_udp_send_seq 側で組み立てるため、先頭余白は不要
    uint8_t chunk[RLOG_DATAGRAM_MAX - RLOG_SEQ_PREFIX_MAX];
    uint64_t cend = 0;
    size_t clen = 0;
    {
        uint32_t save = rl_enter();
        clen = ring_extract_line_locked(rl_head_abs, chunk, sizeof(chunk), &cend);
        rl_exit(save);
    }
    if (clen == 0) return;

    uint32_t seq = rl_seq + 1u; // 送信に成功したときだけ rl_seq に採用
    err_t err = rl_udp_send_seq(seq, chunk, clen);
    if (err == ERR_OK) {
        rl_datagrams++;
        rl_last_tx_us = time_us_64();
        rl_seq = seq;
        if (RLOG_ACK_ENABLE && !ack_mode_off) {
            // stop-and-wait: ここではカーソルを前進させない。
            // ACK 済みになったら先頭の (1) で前進する
            inflight_seq = seq;
            inflight_end_abs = cend;
            inflight_sent_us = time_us_64();
            if (first_send_us == 0) {
                first_send_us = time_us_64(); // ACK 検証 (giveup) の起点
            }
        } else {
            // fire&forget: 送信成功で即前進 (Drop-Oldest が先へ進めていたら巻き戻さない)
            uint32_t save = rl_enter();
            if (rl_head_abs < cend) {
                rl_head_abs = cend;
            }
            rl_exit(save);
        }
    } else {
        rl_send_err_done(err); // 送信失敗: カーソル前進なし (次ティックで再試行)
    }
}

// ---------------------------------------------------------------------------
// Wi-Fi 状態機械 (メインループのみ)
// ---------------------------------------------------------------------------

static const char *wifi_state_name(int s) {
    switch (s) {
        case WIFI_IDLE: return "IDLE";
        case WIFI_CONNECTING: return "CONN";
        case WIFI_JOINED: return "JOIN";
        case WIFI_USER_OFF: return "OFF";
        default: return "?";
    }
}

// udp_recv コールバック。async helper の IRQ 文脈で走るため printf / ロック取得 /
// メモリ確保は禁止し、軽い解析と volatile 代入のみ行う。pbuf は必ず解放する
static void rl_udp_recv_cb(void *arg, struct udp_pcb *pcb, struct pbuf *p,
                           const ip_addr_t *addr, u16_t port) {
    (void) arg; (void) pcb; (void) addr; (void) port;
    if (p == nullptr) return;
    // スキャッタ/ギャザ (pbuf チェーン) に備えて pbuf_copy_partial で最大 15 バイト
    // だけ取る (メモリ確保なし・チェーン追跡は lwIP 内部で完結)
    char buf[16];
    u16_t n = pbuf_copy_partial(p, buf, sizeof(buf) - 1, 0);
    if (n > sizeof(buf) - 1) n = sizeof(buf) - 1;
    buf[n] = '\0';
    // "ACK <数字列>" のみ受け付ける (strtoul 相当の 10 進手書き解析)
    if (n >= 5 && buf[0] == 'A' && buf[1] == 'C' && buf[2] == 'K' && buf[3] == ' ') {
        uint32_t v = 0;
        for (u16_t i = 4; i < n && buf[i] >= '0' && buf[i] <= '9'; i++) {
            v = v * 10u + (uint32_t) (buf[i] - '0');
        }
        // 単調更新のみ (古い番号の遅延 ACK で巻き戻さない)
        if (v > rl_last_ack) {
            rl_last_ack = v;
            // 送信 (または最終再送) からの往復時間を測る。inflight が無ければ測れない
            uint32_t ifs = inflight_seq;
            if (ifs != 0 && v >= ifs) {
                uint32_t rtt = (uint32_t) ((time_us_64() - inflight_sent_us) / 1000ULL);
                ack_rtt_last_ms = rtt;
                if (rtt > ack_rtt_max_ms) {
                    ack_rtt_max_ms = rtt;
                }
            }
        }
    }
    pbuf_free(p);
}

static void udp_open_locked_helper(void) {
    cyw43_arch_lwip_begin();
    if (rl_pcb == nullptr) {
        rl_pcb = udp_new();
    }
    if (rl_pcb != nullptr && rl_target_valid) {
        udp_connect(rl_pcb, &rl_target_addr, RLOG_TARGET_PORT);
        // ACK 受信用コールバック (IRQ 文脈で呼ばれる)
        udp_recv(rl_pcb, rl_udp_recv_cb, nullptr);
        udp_state = UDP_OPENED;
    }
    cyw43_arch_lwip_end();
    if (udp_state == UDP_OPENED) {
        remote_log_eventf("UDP ready t=%us -> %s:%d", rlog_upt_s(), RLOG_TARGET_IP, RLOG_TARGET_PORT);
    }
}

static void udp_close_cleanup(void) {
    if (rl_pcb != nullptr) {
        cyw43_arch_lwip_begin();
        udp_remove(rl_pcb);
        cyw43_arch_lwip_end();
        rl_pcb = nullptr;
    }
    udp_state = UDP_CLOSED;
    // 未 ACK の行は送信カーソル (rl_head_abs) のままリングに残す →
    // 再接続後に新しい seq で送り直される。inflight と giveup 起点は畳む。
    // ARP 状態もクリア (再接続後の解決判定を新規に出させる)
    inflight_seq = 0;
    first_send_us = 0;
    rl_target_arp_state = -1;
}

// 静的 IP の適用 (DHCP を止めて直接アドレスを置く)。再接続後の再適用は netif の
// アドレスが未設定 (0.0.0.0) のときに行うので冪等
static void apply_static_addr(void) {
    struct netif *n = &cyw43_state.netif[CYW43_ITF_STA];
    cyw43_arch_lwip_begin();
    bool need = (ip_2_ip4(&n->ip_addr)->addr == 0);
    if (need) {
        struct dhcp *d = netif_dhcp_data(n);
        if (d != nullptr) {
            dhcp_stop(n);
        }
        netif_set_addr(n, &rl_static_ip, &rl_static_nm, &rl_static_gw);
    }
    cyw43_arch_lwip_end();
    if (need) {
        // ip4addr_ntoa は静的バッファを回して返すため 1 つの printf に複数回渡すと
        // 全部が最後の値 (netmask) になる (実機発覚: 「255.255.255.0 gw=255.255.255.0
        //  nm=255.255.255.0」)。ip4addr_ntoa_r で個別バッファに書いてから渡す
        char s_ip[16], s_gw[16], s_nm[16];
        remote_log_eventf("STATIC IP t=%us %s gw=%s nm=%s",
                          rlog_upt_s(),
                          ip4addr_ntoa_r(ip_2_ip4(&rl_static_ip), s_ip, (int) sizeof(s_ip)),
                          ip4addr_ntoa_r(ip_2_ip4(&rl_static_gw), s_gw, (int) sizeof(s_gw)),
                          ip4addr_ntoa_r(ip_2_ip4(&rl_static_nm), s_nm, (int) sizeof(s_nm)));
    }
}

static void wifi_task(uint64_t now_us) {
    if (RLOG_WIFI_SSID[0] == '\0') {
        return; // 設定なし → 完全惰性
    }

    // 【2026-12-06】ユーザーが `wifi off` で止めている間は何もしない。
    // リングバッファは溜まり続けるが、送信しないので Wi-Fi は沈黙する
    if (wifi_state == WIFI_USER_OFF) {
        return;
    }

    // ペアリング中は Wi-Fi を一時停止する (BL-45)。
    // CYW43 は Wi-Fi と BLE でラジオを共有するため、STA 接続中は BLE の
    // 広告が受理されても電波に乗らないことがある (ホストから発見できない)。
    // 既存ボンドの接続維持は問題ないので、**発見が必要なペアリング中だけ**
    // Wi-Fi を降りて BLE にラジオを明け渡す。ログはリングに溜まり、復帰後に送る
    {
        static bool wifi_paused_for_pairing = false;
        bool pairing = ble_hid_is_pairing();
        if (pairing && !wifi_paused_for_pairing) {
            wifi_paused_for_pairing = true;
            if (wifi_state != WIFI_IDLE) {
                cyw43_wifi_leave(&cyw43_state, CYW43_ITF_STA);
                udp_close_cleanup();
                wifi_state = WIFI_IDLE;
            }
            remote_log_eventf("WIFI PAUSE (pairing) t=%us", rlog_upt_s());
            oled_set_wifi_state("P");
            return;
        }
        if (!pairing && wifi_paused_for_pairing) {
            wifi_paused_for_pairing = false;
            udp_close_cleanup();
            wifi_state = WIFI_IDLE;
            next_connect_attempt_us = now_us; // すぐ再接続
            remote_log_eventf("WIFI RESUME t=%us", rlog_upt_s());
        }
        if (pairing) {
            return; // ペアリング中は Wi-Fi を触らない (ラジオを BLE に)
        }
    }

    // 注意: ここは IP 取得まで見る cyw43_tcpip_link_status() を使うこと。
    // cyw43_wifi_link_status() はドライバレベル (関連付けのみ) で、関連付け後は
    // 永遠に CYW43_LINK_JOIN のまま返すため DHCP 完了 (LINK_UP) を検出できない
    int link = cyw43_tcpip_link_status(&cyw43_state, CYW43_ITF_STA);

    switch (wifi_state) {
        case WIFI_IDLE:
            if (now_us < next_connect_attempt_us) return;
            wifi_state = WIFI_CONNECTING;
            connect_started_us = now_us;
            remote_log_eventf("WIFI connect start t=%us ssid=%s", rlog_upt_s(), rlog_ssid_masked());
            oled_set_wifi_state(".");
            cyw43_arch_wifi_connect_async(RLOG_WIFI_SSID, RLOG_WIFI_PASSWORD,
                                          RLOG_WIFI_PASSWORD[0] ? CYW43_AUTH_WPA2_MIXED_PSK : CYW43_AUTH_OPEN);
            return;

        case WIFI_CONNECTING:
            if (link == CYW43_LINK_UP) {
                wifi_state = WIFI_JOINED;
                rl_quick_retry = 0;
                udp_open_locked_helper();
                unsigned joined_t = rlog_upt_s();
                const ip4_addr_t *ip = netif_ip4_addr(&cyw43_state.netif[CYW43_ITF_STA]);
                // 接続先 AP の BSSID (AiMesh の「遠いノードに繋いでいる」切り分け用)。
                // cyw43 公開 API は CYW43_THREAD_ENTER を内部で取るため
                // (RSSI の前例と同じ扱い) メインループからそのまま呼べる
                uint8_t bssid[6] = {0};
                char bssid_str[24];
                if (cyw43_wifi_get_bssid(&cyw43_state, bssid) == 0) {
                    snprintf(bssid_str, sizeof(bssid_str), "%02x:%02x:%02x:%02x:%02x:%02x",
                             bssid[0], bssid[1], bssid[2], bssid[3], bssid[4], bssid[5]);
                } else {
                    snprintf(bssid_str, sizeof(bssid_str), "??");
                }
                remote_log_eventf("WIFI JOINED t=%us ip=%s bssid=%s",
                                  joined_t, ip4addr_ntoa(ip), bssid_str);
                oled_set_wifi_state("*");
            } else if (link < 0) {
                reconnect_count++; // BADAUTH (-3) 等の失敗も再接続系として数える
                // NONET (-2) / FAIL (-1) は一過性のことが多い。実例: 2026-10-25 は
                // 起動 4 秒のスキャンが BLE 接続とラジオを奪い合って AP のビーコンを
                // 取り逃し st=-2 になり、30 秒固定の待ちで復帰が 37 秒まで遅れた。
                // 短いバックオフで引き直す (2,4,8,16,32 秒)。BADAUTH (-3) は相手側の
                // 認証問題で連打しても悪化するだけなので従来どおり 30 秒のまま。
                uint32_t retry_ms = RLOG_CONNECT_RETRY_MS;
                if (link == CYW43_LINK_NONET || link == CYW43_LINK_FAIL) {
                    const uint32_t shift = (rl_quick_retry < 4) ? rl_quick_retry : 4;
                    retry_ms = 2000u << shift;
                    if (rl_quick_retry < 4) rl_quick_retry++;
                } else {
                    rl_quick_retry = 0;
                }
                char code[16]; // OLED 用の short code (幅は診断値の桁数変動に任せる)
                snprintf(code, sizeof(code), "%d", link);
                remote_log_eventf("WIFI FAIL t=%us st=%s rc=%u (retry in %us)", rlog_upt_s(), code,
                                  (unsigned) reconnect_count, (unsigned) (retry_ms / 1000));
                oled_set_wifi_state(code);
                wifi_state = WIFI_IDLE;
                next_connect_attempt_us = now_us + (uint64_t) retry_ms * 1000ULL;
                udp_close_cleanup();
            } else if (link == CYW43_LINK_NOIP && rl_static_valid) {
                // DHCP を待たず静的アドレスを置く (再接続後も 0.0.0.0 になったら再適用)
                apply_static_addr();
            } else if (connect_started_us != 0 &&
                       now_us > connect_started_us + RLOG_CONNECT_TIMEOUT_MS * 1000ULL) {
                // イベント無しの滞留 (スキャン帰属なし等) を検知して再試行。
                // 診断値の読み取りは lwIP 構造体なので async_context ロック内で行う
                int dhcp_to = -1;
                unsigned js_to = 0;
                unsigned nf_to = 0;
                cyw43_arch_lwip_begin();
                {
                    struct netif *nif_to = &cyw43_state.netif[CYW43_ITF_STA];
                    struct dhcp *d_to = (nif_to != nullptr) ? netif_dhcp_data(nif_to) : nullptr;
                    if (d_to != nullptr) dhcp_to = (int) d_to->state;
                    js_to = (unsigned) cyw43_state.wifi_join_state;
                    nf_to = (unsigned) nif_to->flags;
                }
                cyw43_arch_lwip_end();
                char code[16]; // OLED 用の short code (幅は診断値の桁数変動に任せる)
                remote_log_eventf("WIFI TO t=%us st=%d dhcp=%d js=0x%x nf=0x%x (retry in %ds)",
                                  rlog_upt_s(), link, dhcp_to, js_to, nf_to,
                                  RLOG_CONNECT_RETRY_MS / 1000);
                // OLED は T<dhcp 状態> 表示 (2=INIT は DISCOVER 未発火, 6=SELECTING は
                // DISCOVER 済み OFFER 待ち, 1=REQUESTING は ACK 待ちなどを判別するためのもの)
                snprintf(code, sizeof(code), "T%d", dhcp_to);
                oled_set_wifi_state(code);
                // 進行中の join を明示的に畳む (disassociate) してから 30s 後の再試行に
                // 備える。再試行の connect_async は前試行を abort しないため、
                // 滞留した join 状態が次試行のイベント流に混線するのを防ぐ。
                // (メインループ経由の呼び出しに限定・BLE 体制には触れない)
                cyw43_wifi_leave(&cyw43_state, CYW43_ITF_STA);
                udp_close_cleanup();
                wifi_state = WIFI_IDLE;
                next_connect_attempt_us = now_us + RLOG_CONNECT_RETRY_MS * 1000ULL;
            }
            return;

        case WIFI_JOINED:
            if (link != CYW43_LINK_UP) {
                reconnect_count++;
                remote_log_eventf("WIFI LOST t=%us st=%d rc=%u", rlog_upt_s(), link,
                                  (unsigned) reconnect_count);
                oled_set_wifi_state("?");
                wifi_state = WIFI_IDLE;
                udp_close_cleanup();
                next_connect_attempt_us = now_us + 3000000ULL;
            }
            return;

        default:
            wifi_state = WIFI_IDLE;
            return;
    }
}

// ---------------------------------------------------------------------------
// メインループタスク
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// BLE ヘルス観測 (BL-43/45 ウェッジ用)
// ---------------------------------------------------------------------------
// 目的: 「BLE は繋がったまま転送だけ止まる」ウェッジを数字で捉える。
// リアルタイム経路 (ble_hid) はカウンタ加算のみで、整形・出力はここに限定する。
//   - BLE STALL / BLE STALL END : 受理済み通知が RLOG_BLE_STALL_MS 途絶えた瞬間と復帰
//   - BLE-HB                    : 15 秒ごとの健全性サマリ (変化が無ければ接続中のみ)
// ok/blk/acl の増え方で「フロー制御待ちで捨てている (blk)」「コントローラが
// バッファ不足を返している (acl)」「そもそも通知が来ていない (ok 停止)」を切り分ける
static uint64_t next_ble_chk_us = 0;
static uint64_t next_ble_hb_us = 0;
static bool ble_stall_active = false;
static uint32_t ble_stall_in_mark = 0;  // 直近チェック時の入力数
static uint32_t ble_stall_ok_mark = 0;  // 直近チェック時の受理数
static uint64_t ble_stall_since_us = 0; // 「入力は来たが受理されていない」開始時刻
static uint32_t ble_stall_in_start = 0; // その開始時点の入力数 (未処理件数の算出用)
static uint64_t ble_last_in_us = 0;     // 最後に input が動いた時刻
static uint32_t ble_hb_in = 0;          // 直近 HB 時点の入力数
static uint32_t ble_hb_burst = 0;       // 直近 HB 時点の詰め込み送信数
static uint32_t ble_hb_loops = 0;       // 直近 HB 時点のループ周回数
// 【2026-11-15】直近 HB 時点の HCI イベント総数 (1 秒あたりの到着数を見る)
static uint32_t ble_hb_hci = 0;
// 【2026-11-22】HCI コマンド総数の前回値 (区間差分 = 平常時のコマンドレート)
static uint32_t ble_hb_cmds = 0;
// 【2026-11-22】コマンド種別の前回値 (区間差分を HB に出す)
static uint32_t ble_hb_advE = 0, ble_hb_advP = 0, ble_hb_addr = 0, ble_hb_connU = 0;
static uint32_t ble_hb_leO = 0, ble_hb_link = 0, ble_hb_bb = 0, ble_hb_oth = 0;
static uint32_t ble_hb_rssi_cmd = 0;
static uint64_t ble_hb_us = 0;          // 直近 HB の時刻

static void ble_health_task(uint64_t now_us) {
    if (((int64_t) (next_ble_chk_us - now_us)) > 0) return;
    next_ble_chk_us = now_us + 1000000ULL; // 1 秒周期で判定

    ble_hid_health_t h;
    ble_hid_get_health(&h);

    const bool connected = ble_hid_is_connected();
    const bool ever = (h.last_ok_us != 0);
    const uint32_t tx_ms = ever ? (uint32_t) ((now_us - h.last_ok_us) / 1000ULL) : 0xFFFFFFFFu;

    // 停止判定は「入力は来ているのに、通知が受理されない」状態で行う。
    // 単純な「通知が無い時間」で判定すると、単に無操作のときも停止に見えてしまう。
    // 切断→再接続の直後も入力が来るまで判定しない (前回の受理時刻が古いため)
    const uint32_t in_now = count_ingest;
    const bool in_moved = (in_now != ble_stall_in_mark);
    const bool ok_moved = (h.ok != ble_stall_ok_mark);
    ble_stall_in_mark = in_now;
    ble_stall_ok_mark = h.ok;
    // 【2026-11-15】この秒に入る前から「連続操作中」だったか。
    // omax はこのフラグが立っている間だけ記録する (下の説明を参照)
    const bool dense_before = (now_us < dense_until_us);
    {
        const uint32_t in_sec = mouse_ingest_count - in_per_sec_mark;
        in_per_sec_mark = mouse_ingest_count;
        if (in_sec >= 10) {
            dense_until_us = now_us + 1500000ULL; // 1.5 秒間は連続操作とみなす
        }
    }
    if (in_moved) {
        ble_recent_input = true;
        ble_last_in_us = now_us;
        // 入力が来た秒に限り「最後の送信からの経過」を記録する。
        // 無操作の秒を混ぜると意味がなくなるため in_moved で条件付ける。
        //
        // 【2026-11-15 修正】以前は `tx_ms < 5000` だけで除外していたが、
        // 「1〜5 秒手を止めてから動かした」ときの 1 発目がそのまま入り、
        // 休憩を「詰まり」と誤読していた (2026-11-15 実測: omax>=1000ms の
        // 15 件すべてが放置明け・burst=0・「送るものがあるのに ok が増えない」
        // 窓は 0 件 = 実際には詰まっていない)。
        // 連続操作が 1 秒以上続いた後に限ることで、休憩明けの 1 発目を捨てる。
        // 併せて 5 秒以上は従来どおり除外する (放置後の 1 発目で数十分に跳ねる)。
        if (connected && ever && dense_before && tx_ms != 0xFFFFFFFFu && tx_ms < 5000u && tx_ms > tx_max_ms) {
            tx_max_ms = tx_ms;
        }
        // 入力があるのに送信が 100ms 以上空いたら時刻付きで残す
        if (connected && ever && tx_ms >= 100u && now_us < dense_until_us && (now_us - last_shgap_us) >= 1000000ULL) {
            last_shgap_us = now_us;
            remote_log_eventf("BT SENDGAP ms=%u", (unsigned) tx_ms);
        }
    }
    if (ok_moved) {
        ble_stall_since_us = 0;
    } else if (!connected) {
        // 未接続中の入力は USB 側に流れるのが正常 (BT-OFF 中の USB 使用など)。
        // ここでタイマーを回すと再接続の瞬間に「2 秒止まってる」と誤検知する
        // (2026-10-26 実測: OFF 中 718 件の入力 → 再接続 0.3 秒後に BLE STALL)
        ble_stall_since_us = 0;
        ble_stall_active = false;
    } else if (in_moved && ble_stall_since_us == 0) {
        ble_stall_since_us = now_us;
        ble_stall_in_start = in_now;
    }
    // 入力自体が途絶えたら「未処理の入力」は存在しない → 判定を取り下げる。
    // これが無いと、入力が 1 件来た直後に操作を止めただけで STALL が立ちっぱなしになる
    if (ble_last_in_us != 0 && (now_us - ble_last_in_us) > 2000000ULL) {
        ble_recent_input = false;
    }
    if (ble_stall_since_us != 0 &&
        (now_us - ble_last_in_us) > (uint64_t) RLOG_BLE_STALL_MS * 1000ULL) {
        ble_stall_since_us = 0;
    }

    // 単発の「出力が出なかった入力」(相対移動の集約で 0 になった等) を拾わないため、
    // 未処理が 3 件以上あることも条件にする。本物の停止なら操作中に溜まるので
    // 2 秒以内に必ず満たす (2026-10-27: in=1 の単発で鳴ったため追加)
    const bool stalled = connected && ble_stall_since_us != 0 &&
                         (now_us - ble_stall_since_us) >= (uint64_t) RLOG_BLE_STALL_MS * 1000ULL &&
                         (in_now - ble_stall_in_start) >= 3;
    if (stalled && !ble_stall_active) {
        ble_stall_active = true;
        remote_log_eventf("BLE STALL in=%u/%us ci=%u ok=%u blk=%u acl=%u err=%u cp=%u/%u disc=%u rs=0x%02X",
                          (unsigned) (in_now - ble_stall_in_start),
                          (unsigned) ((now_us - ble_stall_since_us) / 1000000ULL),
                          (unsigned) h.ci, (unsigned) h.ok, (unsigned) h.blocked,
                          (unsigned) h.acl_full, (unsigned) h.err, (unsigned) h.cp_events, (unsigned) h.cp_packets, (unsigned) h.disc, (unsigned) h.disc_reason);
    } else if (!stalled && ble_stall_active) {
        ble_stall_active = false;
        remote_log_eventf("BLE STALL END ok=%u tx=%ums", (unsigned) h.ok, (unsigned) tx_ms);
    }

    if (((int64_t) (next_ble_hb_us - now_us)) <= 0) {
        next_ble_hb_us = now_us + RLOG_BLE_HB_MS * 1000ULL;
        // 入力側の観測値: 前回 HB からの入力数 / 入力間隔の最大値 / ループ速度。
        // かくつきは 5 秒平均の in= では見えないので gmax (最大空白) を持つ。
        // 入力が 1 件も無い区間は gmax を 0 にする (無操作を「空白」と呼ばない)
        const uint32_t in_delta = count_ingest - ble_hb_in;
        const uint32_t burst_delta = h.burst - ble_hb_burst;
        // クレジット返却 (Completed Packets) の増分。0 のままならコントローラが
        // 完了通知を返していない = 膠着の直接証拠 (2026-10-31)
        static uint32_t ble_hb_cp_packets = 0;
        const uint32_t cp_packets_delta = h.cp_packets - ble_hb_cp_packets;
        ble_hb_cp_packets = h.cp_packets;
        const uint32_t gmax_ms = mouse_gap_max_us / 1000u;
        const uint32_t lmax_ms = loop_gap_max_us / 1000u;
        // USB デバイス側の状態 (入力の行き先があるか)
#if defined(ENABLE_BLE) && ENABLE_BLE
        const bool usb_mounted = usb_is_mounted();
        // USB デバイス側 (PC から見たリマッパー) の状態変化を残す。
        // 2026-10-31: フラッシュ直後に macOS が configure に失敗し、12 時間
        // u=0/0 のまま「USB モードなのに無反応」になった。ここで気づけるようにする
        {
            static bool prev_usb_mounted = false;
            if (usb_mounted != prev_usb_mounted) {
                prev_usb_mounted = usb_mounted;
                remote_log_eventf("USB DEV %s", usb_mounted ? "configured" : "unconfigured");
            }
        }
        const bool usb_ready = usb_is_ready();
        const bool usb_susp = usb_is_suspended();
#else
        const bool usb_mounted = false;
        const bool usb_ready = false;
        const bool usb_susp = false;
#endif
        const uint32_t rtt_ms = ack_rtt_last_ms;
        const uint32_t rmax_ms = ack_rtt_max_ms;
        ack_rtt_max_ms = 0;
        uint32_t lps = 0;
        if (ble_hb_us != 0) {
            const uint64_t dt_us = now_us - ble_hb_us;
            if (dt_us != 0) {
                lps = (uint32_t) (((uint64_t) (loop_count - ble_hb_loops)) * 1000000ULL / dt_us);
            }
        }
        // 【2026-11-15】HCI イベントの到着レート (件/秒)。
        // 正常時は毎秒数十件。これが 0 に落ちる瞬間が「チップが黙る」始まり
        const uint32_t hci_delta = h.hci_events - ble_hb_hci;
        // 【2026-11-22】区間あたりの HCI コマンド数。平常時は 5 秒で 2〜4 個程度。
        // 膠着時にここが跳ねたり、nocred が増えていれば「チップが返さない」側
        const uint32_t cmd_delta = h.hci_cmds - ble_hb_cmds;
        ble_hb_cmds = h.hci_cmds;
        // 【2026-11-22】種別ごとの区間差分。平常時は leO (RSSI 取得) が主成分。
        // 膠着時に connU/link/advE が伸びれば、そのコマンドがクレジットを掴んでいる
        const uint32_t d_advE = h.cmd_adv_enable - ble_hb_advE;
        const uint32_t d_advP = h.cmd_adv_params - ble_hb_advP;
        const uint32_t d_addr = h.cmd_adv_addr - ble_hb_addr;
        const uint32_t d_connU = h.cmd_conn_update - ble_hb_connU;
        const uint32_t d_leO = h.cmd_le_other - ble_hb_leO;
        const uint32_t d_link = h.cmd_link_ctrl - ble_hb_link;
        const uint32_t d_bb = h.cmd_ctrl_bb - ble_hb_bb;
        const uint32_t d_oth = h.cmd_other - ble_hb_oth;
        ble_hb_advE = h.cmd_adv_enable;
        ble_hb_advP = h.cmd_adv_params;
        ble_hb_addr = h.cmd_adv_addr;
        ble_hb_connU = h.cmd_conn_update;
        ble_hb_leO = h.cmd_le_other;
        ble_hb_link = h.cmd_link_ctrl;
        ble_hb_bb = h.cmd_ctrl_bb;
        ble_hb_oth = h.cmd_other;
        // 【2026-11-22】RSSI 取得 (OGF 0x05) は LE ではないので独立で数える
        const uint32_t d_rssi = h.cmd_read_rssi - ble_hb_rssi_cmd;
        ble_hb_rssi_cmd = h.cmd_read_rssi;
        const uint32_t hcir = (RLOG_BLE_HB_MS > 0)
                                  ? (uint32_t) (((uint64_t) hci_delta * 1000ULL) / RLOG_BLE_HB_MS)
                                  : 0;
        ble_hb_hci = h.hci_events;
        // 【2026-11-16】CP 到着間隔 (LL 再送の指標)。区間の最大と 60ms 超の回数
        const uint32_t cpg_max = h.cp_gap_max_ms;
        const uint32_t cpg_slow = h.cp_gap_slow;
        const uint32_t cpg_last = h.cp_gap_last_ms;
        ble_hid_reset_cp_gap();
        // 【2026-11-16】RSSI の区間最小/最大 (単発値はフェージングで暴れる)
        const int brssi_min = (int) h.rssi_min;
        const int brssi_max = (int) h.rssi_max;
        ble_hid_reset_rssi_range();
        const uint32_t omax_ms = tx_max_ms; // print 用に退避してからリセット
        const uint32_t lat_ms = h.lat_max_ms;
        tx_max_ms = 0;
        ingest_window_start_us = now_us;
        ingest_gap_max_us = 0;
        ble_hb_in = count_ingest;
        ble_hb_burst = h.burst;
        ble_hid_reset_lat_max(); // 次ウィンドウの最大値を測り直す
        ble_hid_reset_dmax();
        ble_hb_loops = loop_count;
        ble_hb_us = now_us;
        ingest_gap_max_us = 0;
        mouse_gap_max_us = 0;
        loop_gap_max_us = 0;

        if (ever) {
            remote_log_eventf("BLE-HB ci=%u ok=%u blk=%u acl=%u err=%u cp=%u/%u disc=%u rs=0x%02X tx=%ums omax=%ums lat=%ums burst=%u in=%u gmax=%ums dmax=%u sk=%u/%u/%u fl=0x%02X lps=%u lmax=%ums rtt=%ums rmax=%ums u=%u/%u sus=%u clat=%u st=%u cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d ccmd=%d brssi=%d/%d/%d hev=0x%02X hcir=%u cpg=%u/%u/%u reconn=%u bof=%u hcmd=%u/%u/%u/%u/%u/%u/%u/%u/%u/%u nocred=%u",
                              (unsigned) h.ci, (unsigned) h.ok, (unsigned) h.blocked,
                              (unsigned) h.acl_full, (unsigned) h.err, (unsigned) h.cp_events, (unsigned) h.cp_packets, (unsigned) h.disc,
                              (unsigned) h.disc_reason, (unsigned) tx_ms,
                              (unsigned) omax_ms,
                              (unsigned) lat_ms,
                              (unsigned) burst_delta,
                              (unsigned) in_delta, (unsigned) gmax_ms, (unsigned) h.dmax,
                              (unsigned) h.sk_state, (unsigned) h.sk_enc, (unsigned) h.sk_ready,
                              (unsigned) h.flags, (unsigned) lps,
                              (unsigned) lmax_ms, (unsigned) rtt_ms, (unsigned) rmax_ms,
                              (unsigned) usb_mounted, (unsigned) usb_ready,
                              (unsigned) usb_susp,
                              // 2026-10-31: レート低下の原因を数値で見る
                              (unsigned) h.clat, (unsigned) h.st, (unsigned) h.cu,
                              (unsigned) h.acl_run, (unsigned) cp_packets_delta,
                              // 【2026-11-12】寿命仮説の切り分け
                              (unsigned) h.conn_count, (unsigned) remote_log_heap_used(),
                              remote_log_chip_temp_c(),
                              // 【2026-11-13】HCI コマンドクレジットの残量 (1=送れる)
                              hci_can_send_command_packet_now() ? 1 : 0,
                              // 【2026-11-16】BLE の RSSI は 直近/最小/最大。
                              // 単発値はフェージングで -90 まで落ちるため幅で見る
                              (int) h.rssi, brssi_min, brssi_max,
                              (unsigned) h.last_hci_event,
                              (unsigned) hcir,
                              // 【2026-11-16】CP 間隔 最大/60ms超の回数/直近
                              (unsigned) cpg_max, (unsigned) cpg_slow, (unsigned) cpg_last,
                              // 【2026-11-20】直近 60 秒の接続回数 (2 以上で再接続ループ)
                              (unsigned) h.reconn_60s,
                              // 【2026-11-20】連続切断回数 (2 以上でバックオフ中)
                              (unsigned) h.backoff_n,
                              // 【2026-11-22】区間の HCI コマンド数 / クレジット 0 応答の累計
                              // 合計/内訳: advE/advP/addr/connU/leO/link/bb/oth
                              (unsigned) cmd_delta,
                              (unsigned) d_advE, (unsigned) d_advP, (unsigned) d_addr,
                              (unsigned) d_connU, (unsigned) d_leO, (unsigned) d_link,
                              (unsigned) d_bb, (unsigned) d_oth,
                              (unsigned) d_rssi,
                              (unsigned) h.cmd_nocredit);
        } else {
            remote_log_eventf("BLE-HB ci=%u ok=0 blk=%u acl=%u err=%u cp=%u/%u disc=%u rs=0x%02X tx=none in=%u gmax=%ums lps=%u lmax=%ums rtt=%ums rmax=%ums u=%u/%u sus=%u",
                              (unsigned) h.ci, (unsigned) h.blocked,
                              (unsigned) h.acl_full, (unsigned) h.err, (unsigned) h.cp_events, (unsigned) h.cp_packets, (unsigned) h.disc,
                              (unsigned) h.disc_reason,
                              (unsigned) in_delta, (unsigned) gmax_ms, (unsigned) lps,
                              (unsigned) lmax_ms, (unsigned) rtt_ms, (unsigned) rmax_ms,
                              (unsigned) usb_mounted, (unsigned) usb_ready,
                              (unsigned) usb_susp);
        }
    }
}

// 【2026-12-06】ユーザーによる Wi-Fi ログの ON/OFF。
// `wifi off` で止めると Wi-Fi を降りて消費電流が下がる (モバイルバッテリー運用で
// 低負荷カットを避けたいとき、逆に電流を測りたいときに使う)。
// `wifi on` で再接続する。戻り値は操作後の有効状態
bool remote_log_set_enabled(bool enable) {
    if (enable) {
        if (wifi_state == WIFI_USER_OFF) {
            udp_close_cleanup();
            wifi_state = WIFI_IDLE;
            next_connect_attempt_us = time_us_64(); // すぐ再接続
            oled_set_wifi_state(".");
            remote_log_eventf("WIFI USER-ON");
        }
        return true;
    }
    // OFF: まだ IDLE でも USER_OFF にする (以後 wifi_task が何もしない)
    if (wifi_state != WIFI_USER_OFF) {
        remote_log_eventf("WIFI USER-OFF");
        if (wifi_state != WIFI_IDLE) {
            cyw43_wifi_leave(&cyw43_state, CYW43_ITF_STA);
            udp_close_cleanup();
        }
        wifi_state = WIFI_USER_OFF;
        oled_set_wifi_state("-");
    }
    return false;
}

bool remote_log_is_enabled(void) {
    return wifi_state != WIFI_USER_OFF;
}

void remote_log_task(void) {
    uint64_t now_us = time_us_64();
    if (((int64_t) (next_task_us - now_us)) > 0) return;
    next_task_us = now_us + RLOG_FLUSH_INTERVAL_MS * 1000ULL;

    wifi_task(now_us);
    udp_flush_pending();
    ble_health_task(now_us); // BLE ウェッジ観測 (1 秒周期の判定 + 15 秒周期の HB)

    // 5秒毎の生存ピング (リングが詰まっていても出す)
    if (((int64_t) (next_ping_us - now_us)) <= 0) {
        next_ping_us = now_us + RLOG_PING_INTERVAL_MS * 1000ULL;
        size_t pending = (size_t) (rl_tail_abs - rl_head_abs);

        // 診断: DHCP 状態機の位置も添える (lwIP: 2=INIT 6=SELECTING 1=REQUESTING 10=BOUND)。
        // js (cyw43 wifi_join_state) / nf (netif->flags) の 16 進診断は WIFI TO 側に
        // 持たせてあり ALIVE は行長確保のため省略。seq/ack で未達数 (seq-ack) を読む
        struct netif *nif = &cyw43_state.netif[CYW43_ITF_STA];
        int dhcp_state = -1;
        int dhcp_tries = 0;
        int32_t rssi = -127; // STA 非稼働・読み取り失敗時のセンチネル
        (void) 0;
        const char *ip_str = "0.0.0.0";
        static char ip_buf[16];
        cyw43_arch_lwip_begin();
        if (nif != nullptr) {
            struct dhcp *d = netif_dhcp_data(nif);
            if (d != nullptr) {
                dhcp_state = (int) d->state;
                dhcp_tries = (int) d->tries;
            }
            strncpy(ip_buf, ip4addr_ntoa(netif_ip4_addr(nif)), sizeof(ip_buf) - 1);
            ip_buf[sizeof(ip_buf) - 1] = '\0';
            ip_str = ip_buf;
        }
        cyw43_arch_lwip_end();

        // RSSI: 公開 API は内部で CYW43_THREAD_ENTER (async lock, 再入可) を取るので
        // ここから直接呼べる。失敗 (EPERM 等) はセンチネルのまま
        int32_t rssi_val = -127;
        if (cyw43_wifi_get_rssi(&cyw43_state, &rssi_val) == 0) {
            rssi = rssi_val;
            rl_last_rssi = rssi_val;
        }

        remote_log_eventf(
            "ALIVE up=%ds wifi=%s(%d) ip=%s dhcp=%d/%d rssi=%d m=0x%x ci=%u seq=%u ack=%u rtx=%u rc=%u in=%u fwd=%u q=%u dr=%u dg=%u se=%u",
            (unsigned) (now_us / 1000000ULL), wifi_state_name(wifi_state),
            cyw43_tcpip_link_status(&cyw43_state, CYW43_ITF_STA),
            ip_str, dhcp_state, dhcp_tries, (int) rssi,
            (unsigned) ble_hid_get_connected_slot_mask(), (unsigned) ble_hid_get_conn_interval(),
            (unsigned) rl_seq, (unsigned) rl_last_ack, (unsigned) rtx_count,
            (unsigned) reconnect_count,
            (unsigned) count_ingest, (unsigned) count_forward,
            (unsigned) pending, (unsigned) rl_drops,
            (unsigned) rl_datagrams, (unsigned) rl_send_errors);

        // OLED: Wi-Fi 欄に送信エラー (se) を出す。JOINED なのに 0 送信 — が
        // lwIP で拒否されている (se 増加) のかネットワークに出ていないかを
        // UART 無しで判別できる。se != 0 なら "!<下 2 桁>" (例 "!07")、
        // se == 0 なら従来どおり "*"。非 JOINED の他状態コード (".", "?", "T6" など)
        // は Events 側で設定されるためここでは上書きしない。
        // リング書き込みと同じメインループなので追加ロック不要
        // 宛先 ARP 解決の監視 (状態変化時のみ 1 行、開通後のみ)。
        // lwIP は ARP 未解決でも udp_send が ERR_OK を返して ARP キューに積むため、
        // se も OLED も無反応のまま「宛先が間違っていて ARP request だけ出続ける」
        // 状態が検出できない。5 秒周期で ARP 表を引き、解決/未解決の変化点だけ報告する
        if (udp_state == UDP_OPENED && rl_target_valid && rl_pcb != nullptr) {
            struct eth_addr *ea = nullptr;
            const ip4_addr_t *rip = nullptr;
            struct eth_addr mac = {};
            // ARP 表のエントリはロック外で書き換わり得るためロック内でコピーする
            cyw43_arch_lwip_begin();
            s8_t ai = etharp_find_addr(&cyw43_state.netif[CYW43_ITF_STA],
                                       ip_2_ip4(&rl_target_addr), &ea, &rip);
            int arp_state = (ai >= 0 && ea != nullptr) ? 1 : 2;
            if (arp_state == 1) {
                mac = *ea;
            }
            cyw43_arch_lwip_end();
            if (arp_state != rl_target_arp_state) {
                rl_target_arp_state = arp_state;
                if (arp_state == 1) {
                    remote_log_eventf(
                        "RLOG target resolved mac=%02x:%02x:%02x:%02x:%02x:%02x",
                        mac.addr[0], mac.addr[1], mac.addr[2],
                        mac.addr[3], mac.addr[4], mac.addr[5]);
                } else {
                    remote_log_eventf("RLOG target unresolved ip=%s (arp)", RLOG_TARGET_IP);
                }
            }
        }
        if (wifi_state == WIFI_JOINED) {
            char wi_str[4];
            if (rl_send_errors != 0) {
                snprintf(wi_str, sizeof(wi_str), "!%02u", (unsigned) (rl_send_errors % 100));
            } else if (rl_target_arp_state == 2) {
                // JOINED だが宛先の ARP が解決できない = 経路が死んでいる
                // (AP に繋がって見えてもログが届かない状態。2026-10-24 に実際に発生)
                snprintf(wi_str, sizeof(wi_str), "?");
            } else {
                snprintf(wi_str, sizeof(wi_str), "*");
            }
            oled_set_wifi_state(wi_str);
        }

    }
}

void remote_log_init(void) {
    int lock_num = spin_lock_claim_unused(true);
    rl_lock = spin_lock_init((uint) lock_num);
    rl_cs_ready = true;
    rl_head_abs = 0;
    rl_tail_abs = 0;
    rl_mirror_abs = 0;
    rl_seq = 0;
    reconnect_count = 0;
    rl_last_ack = 0;
    inflight_seq = 0;
    inflight_end_abs = 0;
    inflight_sent_us = 0;
    first_send_us = 0;
    rtx_count = 0;
    ack_mode_off = false;
    rl_last_err = 0;
    rl_target_arp_state = -1;

    // STA モードの起動 (cyw43 自体は ble_hid_init() 内で cyw43_arch_init() 済み)。
    // ※これを呼ばないと STA netif が立たず link は永遠に DOWN のまま何も起きない。
    // カントリー指定 (0 以外) はドライバ API に直接渡す。既定値 0 は無効値
    // (CyW43_COUNTRY_WORLDWIDE 'W''W' ではない) のため enable_sta_mode 経由
    // (WORLDWIDE 既定) に落とす。
    // 注意: country 値は #if で評価できない (CYW43_COUNTRY() マクロに cast を含む
    // ためプリプロセッサ演算エラーになる) → 実行時判定に移した
    {
        uint32_t rlog_country = RLOG_WIFI_COUNTRY;
        if (rlog_country != 0) {
            cyw43_wifi_set_up(&cyw43_state, CYW43_ITF_STA, true, rlog_country);
        } else {
            cyw43_arch_enable_sta_mode();
        }
    }

    rl_target_valid = false;
    if (RLOG_TARGET_IP[0] != '\0') {
        rl_target_valid = ipaddr_aton(RLOG_TARGET_IP, &rl_target_addr);
    }

    // 静的 IP (3 揃いで有効)
    rl_static_valid =
        RLOG_STATIC_IP[0] != '\0' && RLOG_STATIC_GATEWAY[0] != '\0' && RLOG_STATIC_NETMASK[0] != '\0' &&
        ipaddr_aton(RLOG_STATIC_IP, &rl_static_ip) &&
        ipaddr_aton(RLOG_STATIC_GATEWAY, &rl_static_gw) &&
        ipaddr_aton(RLOG_STATIC_NETMASK, &rl_static_nm);
    if (rl_static_valid) {
        apply_static_addr();
    }
    // どのビルドが焼かれているかを最初に残す (焼き間違いの検出用)
    remote_log_eventf("BUILD %s %s", REMAPPER_BUILD_TIME, REMAPPER_GIT_SHA);
    // 【2026-11-16】前回のリセット理由を残す。
    // 「ハングして勝手に再起動する」現象で、電源断 (POR/BOR) なのか
    // RUN ピンなのかウォッチドッグなのかを確定させるため。
    // chip_reset のビットは「読むとクリア」されるので起動直後に 1 回だけ読む
    {
        const uint32_t cr = vreg_and_chip_reset_hw->chip_reset;
        const bool por = (cr & VREG_AND_CHIP_RESET_CHIP_RESET_HAD_POR_BITS) != 0;
        const bool run = (cr & VREG_AND_CHIP_RESET_CHIP_RESET_HAD_RUN_BITS) != 0;
        const bool psm = (cr & VREG_AND_CHIP_RESET_CHIP_RESET_HAD_PSM_RESTART_BITS) != 0;
        remote_log_eventf("RESET por=%u run=%u psm=%u wdg=%u raw=0x%06X",
                          por ? 1u : 0u, run ? 1u : 0u, psm ? 1u : 0u,
                          watchdog_caused_reboot() ? 1u : 0u, (unsigned) (cr & 0xFFFFFFu));
    }
#if defined(BLE_LOCK_DISABLE) && BLE_LOCK_DISABLE
    // 切り分け用ビルドの取り違え防止 (常用ビルドでは出ない)
    remote_log_eventf("BUILD VARIANT ble_lock=disabled");
#endif
#if defined(BL45_SKIP_ADDR_CHANGE) && BL45_SKIP_ADDR_CHANGE
    remote_log_eventf("BUILD VARIANT addr_change=skipped");
#endif
#if defined(BL43_NO_FLOW_CONTROL) && BL43_NO_FLOW_CONTROL
    // 【2026-11-12】BL-43 フロー制御設定の A/B 用 (焼き間違い検出)
    remote_log_eventf("BUILD VARIANT bl43_flowctl=off");
#endif
#if defined(BLE_LAT_WATCH_ENABLE) && !BLE_LAT_WATCH_ENABLE
    // 【2026-11-12】LAT-HIGH 自発再接続を無効化したビルド (焼き間違い検出)
    remote_log_eventf("BUILD VARIANT lat_watch=off");
#endif
#if defined(BLE_PARAM_REQ_ENABLE) && !BLE_PARAM_REQ_ENABLE
    // 【2026-11-15】接続パラメータ再要求を無効化した A/B ビルド (焼き間違い検出)
    remote_log_eventf("BUILD VARIANT param_req=off");
#endif
#if defined(FLASH_STRESS_MS) && FLASH_STRESS_MS > 0
    // 【2026-11-13】Flash 書き込みストレス (検証専用)
    remote_log_eventf("BUILD VARIANT flash_stress=%d", (int) FLASH_STRESS_MS);
#endif
#if defined(STALL_EMU_MS) && STALL_EMU_MS > 0
    // 【2026-11-13】IRQ 停止ストレス (検証専用)
    remote_log_eventf("BUILD VARIANT stall_emu=%d/%d", (int) STALL_EMU_MS, (int) STALL_EMU_US);
#endif
#if defined(CMD_COLLIDE_US) && CMD_COLLIDE_US > 0
    // 【2026-11-13】コマンド衝突テスト (検証専用)
    remote_log_eventf("BUILD VARIANT cmd_collide=%d", (int) CMD_COLLIDE_US);
#endif
#if defined(REPRO_CYCLE_MS) && REPRO_CYCLE_MS > 0
    // 【2026-11-14】膠着の再現テスト (検証専用)
    remote_log_eventf("BUILD VARIANT repro=%d", (int) REPRO_CYCLE_MS);
#endif
#if defined(REPRO_FLOOD_MS) && REPRO_FLOOD_MS > 0
    // 【2026-11-14】膠着の再現テスト (送信し続ける版)
    remote_log_eventf("BUILD VARIANT repro_flood=%d", (int) REPRO_FLOOD_MS);
#endif

    remote_log_eventf("RLOG init target=%s:%d ssid=%s ip=%s",
                      RLOG_TARGET_IP, RLOG_TARGET_PORT, rlog_ssid_masked(),
                      rl_static_valid ? "static" : "dhcp");

    const uint64_t boot_grace_us = 3000000ULL; // BLE 起動を優先させる 3 秒猶予
    next_connect_attempt_us = time_us_64() + boot_grace_us;
    next_ping_us = time_us_64() + (RLOG_ALIVE_MS * 1000ULL);

    remote_log_eventf("RLOG init target=%s:%d ssid=%s ok",
                      RLOG_TARGET_IP, RLOG_TARGET_PORT, rlog_ssid_masked());
}

#endif // ENABLE_REMOTE_LOG
