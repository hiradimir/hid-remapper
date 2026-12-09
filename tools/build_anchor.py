#!/usr/bin/env python3
"""3a8d85b (BL-45 アンカー) に、今日の修正・観測をすべて載せるパッチ。

使い方 (リポジトリのルートで):
  WT=/private/var/folders/.../opencode/wt_anchor
  git worktree prune && rm -rf $WT && git worktree add $WT 3a8d85b
  cp firmware/src/remote_log_net.h $WT/firmware/src/     # secret (読み書き注意)
  python3 tools/build_anchor.py $WT
  cd $WT/firmware
  R=<リポジトリ>/firmware
  for d in pico-sdk tinyusb Pico-PIO-USB usb_midi_host; do ln -s $R/$d .; done
  mkdir -p build && cd build
  cmake .. -DPICO_BOARD=pico_w -DPICO_DUAL_PIO_USB_DP_PIN=2 -DENABLE_BLE=ON \
        -DENABLE_OLED=ON -DENABLE_REMOTE_LOG=ON -DBLE_LOCK_DISABLE=ON
  make -j$(sysctl -n hw.ncpu) remapper
  # 焼く前に検算:
  #   strings build/remapper.uf2 | grep -o "ble_lock=[a-z]*"   -> disabled
  #   strings build/remapper.uf2 | grep -c FLOWCTL-WEDGE       -> 1 以上
  #   strings build/remapper.uf2 | grep -c 192.168.215.1       -> 0 (誤設定検出)
"""
import sys

WT = sys.argv[1]


def patch(path, subs):
    s = open(path).read()
    for a, b in subs:
        assert s.count(a) == 1, (path, s.count(a), a[:60])
        s = s.replace(a, b)
    open(path, 'w').write(s)


# --- ble_hid.cc -------------------------------------------------------------
patch(WT + '/firmware/src/ble_hid.cc', [
    # ペーシングは本番ビルドと同じ既定 (interval - 500us = 14.5ms) に揃える
    ('#include "btstack_tlv_flash_bank.h"',
     '// ペーシング: 既定 (interval - 500us = 14.5ms)。本番ビルドと条件を揃える\n'
     '#include "btstack_tlv_flash_bank.h"'),

    # 状態変数
    ("static volatile int adv_enable_req = 0;",
     "static volatile bool ctrl_reset_pending = false;   // 0x57 膠着からの復旧\n"
     "static volatile bool ctrl_reload_btcore = false;   // 膠着時に BT コア再投入\n"
     "static volatile bool health_tx_stalled = false;   // 接続中だが送信不能\n"
     "static volatile bool adv_enable_pending = false;  // 遅延させる広告有効化\n"
     "static uint64_t adv_enable_at_us = 0;\n"
     "static volatile bool dormant_retry = false;       // 再接続タイムアウト後の電波OFF\n"
     "static uint64_t dormant_last_try_us = 0;\n"
     "\n"
     "static volatile int adv_enable_req = 0;"),

    ("static volatile uint32_t health_blocked = 0;",
     "static volatile uint32_t health_blocked = 0;\n"
     "static volatile uint32_t health_cp_events = 0;\n"
     "static volatile uint32_t health_cp_packets = 0;"),

    ("    out->blocked = health_blocked;",
     "    out->blocked = health_blocked;\n"
     "    out->cp_events = health_cp_events;\n"
     "    out->cp_packets = health_cp_packets;"),

    # 遅延広告 + 0x57 watchdog (タスク先頭)
    ("    // 広告の張り直し (BL-45): 要求は出したのにコントローラが受理していない、",
     """    // 遅延させた広告有効化 (disable と同時だと打ち消されるため 200ms 後)
    if (adv_enable_pending && now_us >= adv_enable_at_us) {
        adv_enable_pending = false;
        adv_set(1);
    }

    // 0x57 (ACL バッファ満杯) の連発で通知が止まったらコントローラを再起動する。
    // ただしホストのスリープ中も同じ症状になるため、しきい値は 120 秒と長め
    // (2026-10-30: 10 秒で再起動したら Mac が再接続しなくなった実害 3 回)
    {
        static uint32_t last_ok = 0;
        static uint32_t acl_at_last_ok = 0;
        static uint64_t last_ok_us = 0;
        static bool was_connected = false;
        static uint64_t cooldown_until_us = 0;
        static uint64_t connected_since_us = 0;
        bool connected_now = (current_state == BLE_STATE_CONNECTED);
        if (connected_now && !was_connected) {
            last_ok = health_ok;
            acl_at_last_ok = health_acl_full;
            last_ok_us = now_us;
            connected_since_us = now_us;
        }
        was_connected = connected_now;

        if (health_ok != last_ok) {
            last_ok = health_ok;
            acl_at_last_ok = health_acl_full;
            last_ok_us = now_us;
            health_tx_stalled = false;
        } else if (connected_now && !ctrl_reset_pending && now_us >= cooldown_until_us &&
                   (health_acl_full - acl_at_last_ok) >= 40 &&
                   (now_us - last_ok_us) > 120000000ULL &&
                   (now_us - connected_since_us) > 15000000ULL) {
            cooldown_until_us = now_us + 60000000ULL;
            health_tx_stalled = true;
            remote_log_eventf("BT FLOWCTL-WEDGE ok_stall=%us acl=%u -> power-cycle+reload",
                              (unsigned) ((now_us - last_ok_us) / 1000000ULL),
                              (unsigned) (health_acl_full - acl_at_last_ok));
            ctrl_reset_pending = true;
            ctrl_reload_btcore = true;
            hci_power_control(HCI_POWER_OFF);
            return;
        }
    }

    // 広告の張り直し (BL-45): 要求は出したのにコントローラが受理していない、"""),

    # 有効化を遅延 (apply_slot_identity 末尾)
    ("""    // アドバタイズ即時有効化
    adv_set(1);""",
     """    // アドバタイズ有効化は 200ms 遅らせる
    adv_enable_pending = true;
    adv_enable_at_us = time_us_64() + 200000ULL;"""),

    # タイムアウトで休眠
    ("""        remote_log_eventf("RECONN-TO radio-off");
        adv_set(0);
        current_state = BLE_STATE_STANDBY_SILENT;""",
     """        remote_log_eventf("RECONN-TO radio-off (dormant)");
        adv_set(0);
        dormant_retry = true;
        current_state = BLE_STATE_STANDBY_SILENT;"""),

    # 明示 OFF では休眠にしない
    ("""            current_state = BLE_STATE_STANDBY_SILENT;
            update_ui_for_state(current_state);
            oled_set_radio_off(true);""",
     """            dormant_retry = false;
            current_state = BLE_STATE_STANDBY_SILENT;
            update_ui_for_state(current_state);
            oled_set_radio_off(true);"""),

    # 接続で休眠解除
    ('        printf("[BT] Connection stabilized -> CONNECTED (Ready to send)\\r\\n");',
     '        printf("[BT] Connection stabilized -> CONNECTED (Ready to send)\\r\\n");\n'
     '        dormant_retry = false;'),

    # 公開 API
    ("""bool ble_hid_is_connected(void) {
    return current_state == BLE_STATE_CONNECTED;
}""",
     """bool ble_hid_is_connected(void) {
    return current_state == BLE_STATE_CONNECTED;
}

bool ble_hid_is_tx_stalled(void) {
    return health_tx_stalled;
}

bool ble_hid_is_dormant(void) {
    return dormant_retry;
}

void ble_hid_wake_from_dormant(void) {
    if (!dormant_retry) return;
    if (current_state != BLE_STATE_STANDBY_SILENT) return;
    uint64_t now_us = time_us_64();
    if (now_us - dormant_last_try_us < 5000000ULL) return;
    dormant_last_try_us = now_us;
    dormant_retry = false;
    btstack_run_loop_remove_timer(&reconnect_timeout_timer);
    ble_lock();
    current_state = BLE_STATE_RECONNECTING;
    update_ui_for_state(current_state);
    apply_slot_identity(current_slot);
    ble_unlock();
    remote_log_eventf("BT WAKE-RETRY slot=%d", current_slot + 1);
}"""),

    # トランスポート選択
    ("    bool curr_ble_connected = ble_hid_is_connected();",
     "    bool curr_ble_connected = ble_hid_is_connected() && !ble_hid_is_tx_stalled();"),

    # transport 入口で休眠復帰
    ("""void ble_transport_task(ble_send_report_fn_t do_send_usb) {
    static bool prev_ble_connected = false;""",
     """void ble_transport_task(ble_send_report_fn_t do_send_usb) {
    if (or_items > 0 && dormant_retry) {
        ble_hid_wake_from_dormant();
    }
    static bool prev_ble_connected = false;"""),

    # STACK: 復旧時の電源ON + 広告状態のリセット
    ('            remote_log_eventf("STACK st=%d", state);',
     """            remote_log_eventf("STACK st=%d", state);
            if (state == HCI_STATE_OFF && ctrl_reset_pending) {
                ctrl_reset_pending = false;
                bool reload = ctrl_reload_btcore;
                ctrl_reload_btcore = false;
                if (reload) {
                    cyw43_arch_lwip_begin();
                    cyw43_state.bt_loaded = false;
                    cyw43_arch_lwip_end();
                }
                remote_log_eventf("BT FLOWCTL-RESET ctrl power-on reload=%d", reload ? 1 : 0);
                hci_power_control(HCI_POWER_ON);
                return;
            }"""),

    ("            if (state == HCI_STATE_WORKING) {",
     """            if (state == HCI_STATE_WORKING) {
                gap_advertisements_enable(0);"""),

    # 切断完了でも広告を張り直す (ユーザーの OFF 指示時は除く)
    # 【2026-11-20 修正】スロット切替中 (switch_pending) も張り直さない。
    # 切替時に 200ms 後に前のスロットで広告が再開すると、slot_transition の
    # 待ち時間より先に前のホストが接続してしまう (実測: 800ms に延ばした直後、
    # 切替の 300ms 後に Mac が slot=1 へ接続し slot1 として動いた)
    ("            uint8_t reason = hci_event_disconnection_complete_get_reason(packet);",
     """            proact_pending_us = 0; // 切断完了 = チップは生きている (PROACT 監視を解除)
            if (!switch_pending && !pending_toggle_off) {
                adv_enable_pending = true;
                adv_enable_at_us = time_us_64() + 200000ULL;
                // 【2026-11-13】切断完了 → 広告が立ち上がるまでの監視を開始
                adv_pending_since_us = time_us_64();
            }
            uint8_t reason = hci_event_disconnection_complete_get_reason(packet);"""),
    ("""                if (pending_toggle_off) {
                    pending_toggle_off = false;
                    is_pairing_mode = false;
                    adv_set(0);""",
     """                if (pending_toggle_off) {
                    pending_toggle_off = false;
                    is_pairing_mode = false;
                    adv_enable_pending = false;
                    adv_set(0);"""),

    # Completed Packets の観測
    ("        case HCI_EVENT_COMMAND_COMPLETE: {",
     """        case HCI_EVENT_NUMBER_OF_COMPLETED_PACKETS: {
            const uint8_t* p = packet + 2;
            uint8_t n = *p++;
            uint32_t total = 0;
            for (uint8_t i = 0; i < n; i++) {
                p += 2;
                total += (uint32_t) p[0] | ((uint32_t) p[1] << 8);
                p += 2;
            }
            health_cp_events++;
            health_cp_packets += total;
            break;
        }

        case HCI_EVENT_COMMAND_COMPLETE: {"""),

    # マウスペーシング
    ("                    uint32_t pace_us = (interval_us > 500) ? (interval_us - 500) : 14500;",
     """#if defined(BLE_MOUSE_PACE_MARGIN_US)
                    const uint32_t pace_margin = (uint32_t) BLE_MOUSE_PACE_MARGIN_US;
#else
                    const uint32_t pace_margin = 500;
#endif
                    uint32_t pace_us = (interval_us > pace_margin + 1000)
                                           ? (interval_us - pace_margin)
                                           : 14500;"""),
])

# --- ble_hid.h --------------------------------------------------------------
patch(WT + '/firmware/src/ble_hid.h', [
    ("bool ble_hid_is_connected(void);",
     "bool ble_hid_is_connected(void);\n"
     "bool ble_hid_is_tx_stalled(void);\n"
     "bool ble_hid_is_dormant(void);\n"
     "void ble_hid_wake_from_dormant(void);"),
    ("static inline bool ble_hid_is_connected(void) { return false; }",
     "static inline bool ble_hid_is_connected(void) { return false; }\n"
     "static inline bool ble_hid_is_tx_stalled(void) { return false; }\n"
     "static inline bool ble_hid_is_dormant(void) { return false; }\n"
     "static inline void ble_hid_wake_from_dormant(void) {}"),
    ("    out->blocked = 0;",
     "    out->blocked = 0;\n    out->cp_events = 0;\n    out->cp_packets = 0;"),
    ("bool usb_is_ready(void);",
     "bool usb_is_ready(void);\nbool usb_is_suspended(void);"),
])

# 構造体に cp フィールドを足す
p = WT + '/firmware/src/ble_hid.h'
s = open(p).read()
anchor = "    uint32_t blocked;"
i = s.index(anchor)
j = s.index('\n', i)
s = s[:j + 1] + "    uint32_t cp_events;\n    uint32_t cp_packets;\n" + s[j + 1:]
open(p, 'w').write(s)

# --- main.cc ----------------------------------------------------------------
patch(WT + '/firmware/src/main.cc', [
    ("""extern "C" bool usb_is_ready(void) {
    return tud_hid_n_ready(0) || tud_suspended();
}""",
     """extern "C" bool usb_is_ready(void) {
    return tud_hid_n_ready(0) || tud_suspended();
}

extern "C" bool usb_is_suspended(void) {
    return tud_suspended();
}"""),
    ("        tud_task();",
     """        tud_task();
        // USB が列挙されないまま 3 秒経過したら D+ を落として再接続を促す (最大 5 回)
        {
            static uint64_t usb_retry_next_us = 0;
            static uint64_t usb_reconnect_at_us = 0;
            static int usb_retry_count = 0;
            uint64_t now_usb = time_us_64();
            if (tud_mounted()) {
                usb_retry_count = 0;
            } else if (usb_reconnect_at_us == 0 && usb_retry_count < 5 &&
                       now_usb >= usb_retry_next_us) {
                usb_retry_next_us = now_usb + 3000000ULL;
                usb_retry_count++;
                tud_disconnect();
                usb_reconnect_at_us = now_usb + 100000ULL;
                printf("[USB] not mounted -> re-attach (%d/5)\\r\\n", usb_retry_count);
            }
            if (usb_reconnect_at_us != 0 && now_usb >= usb_reconnect_at_us) {
                usb_reconnect_at_us = 0;
                tud_connect();
            }
        }"""),
])

# --- oled.cc ----------------------------------------------------------------
patch(WT + '/firmware/src/oled.cc', [
    ('snprintf(line0, sizeof(line0), "%s\\x86.USB-OUT          ", tx_icon);',
     'snprintf(line0, sizeof(line0), "%s\\x86%cUSB-OUT         ", tx_icon, hb_char);'),
])

# --- remote_log.cc ----------------------------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("        const uint32_t lmax_ms = loop_gap_max_us / 1000u;",
     """        const uint32_t lmax_ms = loop_gap_max_us / 1000u;
#if defined(ENABLE_BLE) && ENABLE_BLE
        const bool usb_mounted = usb_is_mounted();
        const bool usb_ready = usb_is_ready();
        const bool usb_susp = usb_is_suspended();
#else
        const bool usb_mounted = false;
        const bool usb_ready = false;
        const bool usb_susp = false;
#endif"""),


])

# 複数箇所に効かせたい置換 (HB 2 種 + STALL)
p = WT + '/firmware/src/remote_log.cc'
s = open(p).read()
s = s.replace('blk=%u acl=%u disc=%u', 'blk=%u acl=%u cp=%u/%u disc=%u')
s = s.replace('rtt=%ums rmax=%ums",', 'rtt=%ums rmax=%ums u=%u/%u sus=%u",')
s = s.replace('(unsigned) h.acl_full, (unsigned) h.disc,',
              '(unsigned) h.acl_full, (unsigned) h.cp_events, (unsigned) h.cp_packets, (unsigned) h.disc,')
s = s.replace('(unsigned) lmax_ms, (unsigned) rtt_ms, (unsigned) rmax_ms);',
              '(unsigned) lmax_ms, (unsigned) rtt_ms, (unsigned) rmax_ms,\n'
              '                              (unsigned) usb_mounted, (unsigned) usb_ready, (unsigned) usb_susp);')
open(p, 'w').write(s)

# --- oled.cc: I2C エラー時の再初期化 --------------------------------------
patch(WT + '/firmware/src/oled.cc', [
    ("""static bool ssd1306_cmd(uint8_t cmd) {
    uint8_t buf[2] = {0x00, cmd};
    int res = i2c_write_timeout_us(I2C_PORT, SSD1306_I2C_ADDR, buf, 2, false, I2C_TIMEOUT_US);
    return res == 2;
}""",
     """static volatile bool oled_bus_error = false;

static bool ssd1306_cmd(uint8_t cmd) {
    uint8_t buf[2] = {0x00, cmd};
    int res = i2c_write_timeout_us(I2C_PORT, SSD1306_I2C_ADDR, buf, 2, false, I2C_TIMEOUT_US);
    if (res != 2) {
        oled_bus_error = true;
        return false;
    }
    return true;
}"""),
    ("""        int res = i2c_write_timeout_us(I2C_PORT, SSD1306_I2C_ADDR, buf, chunk + 1, false, I2C_TIMEOUT_US);
        if (res != (int)(chunk + 1)) {
            return false;
        }""",
     """        int res = i2c_write_timeout_us(I2C_PORT, SSD1306_I2C_ADDR, buf, chunk + 1, false, I2C_TIMEOUT_US);
        if (res != (int)(chunk + 1)) {
            oled_bus_error = true;
            return false;
        }"""),
    ("void oled_init(void) {", "static void ssd1306_apply_init(void);\n\nvoid oled_init(void) {"),
    ("    oled_present = true;\n\n    ssd1306_cmd(0x20); ssd1306_cmd(0x00); // Horizontal addressing mode",
     "    oled_present = true;\n\n    ssd1306_apply_init();\n}\n\nstatic void ssd1306_apply_init(void) {\n    ssd1306_cmd(0xAE);\n    ssd1306_cmd(0x20); ssd1306_cmd(0x00); // Horizontal addressing mode"),
    ("    need_redraw = false;\n    last_refresh_us = now_us;",
     """    static uint64_t last_reinit_us = 0;
    if (oled_bus_error && (now_us - last_reinit_us) > 1000000ULL) {
        oled_bus_error = false;
        last_reinit_us = now_us;
        ssd1306_apply_init();
        need_redraw = true;
        printf("[OLED] I2C error -> re-init\\r\\n");
    }

    need_redraw = false;
    last_refresh_us = now_us;"""),
])

# --- 追加修正: 全離下 / 休眠表示 ------------------------------------------
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""static void send_all_release_reports(void) {
    // USB 側にキーボード全離下を送信
    usb_clear_kbd_report();

    // BLE 側にもキーボード全離下を送信
    if (ble_hid_is_connected()) {
        uint8_t zero_kbd[16] = {0};
        ble_hid_send_report(2, zero_kbd, sizeof(zero_kbd));
    }
}""",
     """static void send_all_release_reports(void) {
    usb_clear_kbd_report();
    if (ble_hid_is_connected()) {
        uint8_t zero_kbd[16] = {0};
        uint8_t zero_mouse[9] = {0};
        uint8_t zero_consumer[1] = {0};
        ble_hid_send_report(2, zero_kbd, sizeof(zero_kbd));
        ble_hid_send_report(1, zero_mouse, sizeof(zero_mouse));
        ble_hid_send_report(3, zero_consumer, sizeof(zero_consumer));
    }
}"""),
    ('        printf("[BT] Connection stabilized -> CONNECTED (Ready to send)\\r\\n");',
     """        printf("[BT] Connection stabilized -> CONNECTED (Ready to send)\\r\\n");
        {
            uint8_t z_kbd[16] = {0};
            uint8_t z_mouse[9] = {0};
            uint8_t z_consumer[1] = {0};
            if (ble_kbd_ready) {
                hids_device_send_input_report_for_id(con_handle, 2, z_kbd, sizeof(z_kbd));
            }
            if (ble_mouse_ready) {
                hids_device_send_input_report_for_id(con_handle, 1, z_mouse, sizeof(z_mouse));
            }
            if (ble_consumer_ready) {
                hids_device_send_input_report_for_id(con_handle, 3, z_consumer, sizeof(z_consumer));
            }
            remote_log_eventf("BT RELEASE-ALL on connect");
        }"""),
    ("        remote_log_eventf(\"RECONN-TO radio-off (dormant)\");\n        adv_set(0);\n        dormant_retry = true;",
     "        remote_log_eventf(\"RECONN-TO radio-off (dormant)\");\n        adv_set(0);\n        dormant_retry = true;\n        oled_set_radio_off(true);"),
    ("    btstack_run_loop_remove_timer(&reconnect_timeout_timer);\n    ble_lock();\n    current_state = BLE_STATE_RECONNECTING;",
     "    btstack_run_loop_remove_timer(&reconnect_timeout_timer);\n    oled_set_radio_off(false);\n    ble_lock();\n    current_state = BLE_STATE_RECONNECTING;"),
])

# --- OLED: 宛先未解決なら "?" --------------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("""            if (rl_send_errors != 0) {
                snprintf(wi_str, sizeof(wi_str), "!%02u", (unsigned) (rl_send_errors % 100));
            } else {
                snprintf(wi_str, sizeof(wi_str), "*");
            }""",
     """            if (rl_send_errors != 0) {
                snprintf(wi_str, sizeof(wi_str), "!%02u", (unsigned) (rl_send_errors % 100));
            } else if (rl_target_arp_state == 2) {
                snprintf(wi_str, sizeof(wi_str), "?");
            } else {
                snprintf(wi_str, sizeof(wi_str), "*");
            }"""),
])

# --- Wi-Fi NONET/FAIL の短いバックオフ --------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("static uint64_t connect_started_us = 0;",
     "static uint64_t connect_started_us = 0;\n"
     "// NONET/FAIL (一過性) の短いバックオフ用カウンタ。JOINED で 0 に戻す\n"
     "static uint8_t rl_quick_retry = 0;"),
    ("            if (link == CYW43_LINK_UP) {\n                wifi_state = WIFI_JOINED;",
     "            if (link == CYW43_LINK_UP) {\n                wifi_state = WIFI_JOINED;\n"
     "                rl_quick_retry = 0;"),
    ("""                reconnect_count++; // BADAUTH (-3) 等の失敗も再接続系として数える
                char code[16];""",
     """                reconnect_count++; // BADAUTH (-3) 等の失敗も再接続系として数える
                uint32_t retry_ms = RLOG_CONNECT_RETRY_MS;
                if (link == CYW43_LINK_NONET || link == CYW43_LINK_FAIL) {
                    const uint32_t shift = (rl_quick_retry < 4) ? rl_quick_retry : 4;
                    retry_ms = 2000u << shift;
                    if (rl_quick_retry < 4) rl_quick_retry++;
                } else {
                    rl_quick_retry = 0;
                }
                char code[16];"""),
    ("""                remote_log_eventf("WIFI FAIL t=%us st=%s rc=%u (retry in %ds)", rlog_upt_s(), code,
                                  (unsigned) reconnect_count, RLOG_CONNECT_RETRY_MS / 1000);""",
     """                remote_log_eventf("WIFI FAIL t=%us st=%s rc=%u (retry in %us)", rlog_upt_s(), code,
                                  (unsigned) reconnect_count, (unsigned) (retry_ms / 1000));"""),
    ("                next_connect_attempt_us = now_us + RLOG_CONNECT_RETRY_MS * 1000ULL;\n                udp_close_cleanup();",
     "                next_connect_attempt_us = now_us + (uint64_t) retry_ms * 1000ULL;\n                udp_close_cleanup();"),
])

# --- 入力再開マーカー / STALL 閾値 2 秒 ------------------------------------
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""    if (status == ERROR_CODE_SUCCESS) {
        health_ok++;
        health_last_ok_us = time_us_64();""",
     """    if (status == ERROR_CODE_SUCCESS) {
        // 「放置 -> 触った」遷移のマーカー (直後に DISC が出れば引き金が再開だと分かる)
        static uint64_t last_send_us = 0;
        const uint64_t now_us = time_us_64();
        if (last_send_us != 0 && (now_us - last_send_us) >= 10000000ULL) {
            remote_log_eventf("BT RESUME gap=%us", (unsigned) ((now_us - last_send_us) / 1000000ULL));
        }
        last_send_us = now_us;
        health_ok++;
        health_last_ok_us = now_us;"""),
])
patch(WT + '/firmware/src/remote_log.cc', [
    ("#define RLOG_BLE_STALL_MS 5000 // 通知がこれだけ途絶えたら「停止」とみなす",
     "#define RLOG_BLE_STALL_MS 2000 // 短い止まりも拾う (入力が無ければ判定は取り下げ)"),
])

# --- OLED: 向き設定の再表明 ------------------------------------------------
REASSERT = """// 向き・表示設定の再表明。0xC8 (COM 走査方向) を I2C で取りこぼすと
// 上下反転のまま固まる症状が出たため、1 秒ごとに送り直して自己修復させる
static void ssd1306_reassert_settings(void) {
    ssd1306_cmd(0x20); ssd1306_cmd(0x00);
    ssd1306_cmd(0xA8); ssd1306_cmd(SSD1306_HEIGHT - 1);
    ssd1306_cmd(0xD3); ssd1306_cmd(0x00);
    ssd1306_cmd(0x40);
    ssd1306_cmd(0xA1);
    ssd1306_cmd(0xC8);
#if SSD1306_HEIGHT == 32
    ssd1306_cmd(0xDA); ssd1306_cmd(0x02);
#else
    ssd1306_cmd(0xDA); ssd1306_cmd(0x12);
#endif
    ssd1306_cmd(0x8D); ssd1306_cmd(0x14);
    ssd1306_cmd(0xA4);
    ssd1306_cmd(0xA6);
    ssd1306_cmd(0x2E);
}

void oled_set_mode(bool ble_mode) {"""
patch(WT + '/firmware/src/oled.cc', [
    ("void oled_set_mode(bool ble_mode) {", REASSERT),
    ("""    need_redraw = false;
    last_refresh_us = now_us;""",
     """    need_redraw = false;
    last_refresh_us = now_us;

    static uint64_t last_reassert_us = 0;
    if (now_us - last_reassert_us >= 1000000ULL) {
        last_reassert_us = now_us;
        ssd1306_reassert_settings();
    }"""),
])

# --- OLED: 再初期化回数のログ --------------------------------------------
patch(WT + '/firmware/src/oled.cc', [
    ("#include \"ble_hid.h\"", "#include \"ble_hid.h\"\n#include \"remote_log.h\""),
    ("static volatile bool oled_bus_error = false;",
     "static volatile bool oled_bus_error = false;\nstatic uint32_t oled_reinit_count = 0;"),
    ("""        ssd1306_apply_init();
        need_redraw = true;
        printf("[OLED] I2C error -> re-init\\r\\n");""",
     """        ssd1306_apply_init();
        need_redraw = true;
        oled_reinit_count++;
        printf("[OLED] I2C error -> re-init (#%u)\\r\\n", (unsigned) oled_reinit_count);
        remote_log_eventf("OLED REINIT n=%u", (unsigned) oled_reinit_count);"""),
])

# --- STALL: 未接続中は判定しない ------------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("""    if (ok_moved) {
        ble_stall_since_us = 0;
    } else if (in_moved && ble_stall_since_us == 0) {""",
     """    if (ok_moved) {
        ble_stall_since_us = 0;
    } else if (!connected) {
        // 未接続中の入力は USB 側に流れるのが正常 (BT-OFF 中の USB 使用など)。
        // ここでタイマーを回すと再接続の瞬間に誤検知する
        ble_stall_since_us = 0;
        ble_stall_active = false;
    } else if (in_moved && ble_stall_since_us == 0) {"""),
])

# --- STALL: 未処理 3 件以上を条件に ----------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("""    const bool stalled = connected && ble_stall_since_us != 0 &&
                         (now_us - ble_stall_since_us) >= (uint64_t) RLOG_BLE_STALL_MS * 1000ULL;""",
     """    const bool stalled = connected && ble_stall_since_us != 0 &&
                         (now_us - ble_stall_since_us) >= (uint64_t) RLOG_BLE_STALL_MS * 1000ULL &&
                         (in_now - ble_stall_in_start) >= 3;"""),
])

# --- OLED: 10fps 描画 ------------------------------------------------------
patch(WT + '/firmware/src/oled.cc', [
    ("""    // 約 25 FPS (40ms) または 状態変更時に描画
    if (!need_redraw && (now_us - last_refresh_us < 40000)) {""",
     """    // 約 10 FPS (100ms) または 状態変更時に描画 (バス負荷を下げる)
    if (!need_redraw && (now_us - last_refresh_us < 100000)) {"""),
])

# --- omax / gmax の区間外ギャップ除外 -------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("static uint64_t last_ingest_us = 0;",
     "static uint64_t last_ingest_us = 0;\n"
     "static uint64_t ingest_window_start_us = 0;\n"
     "static uint32_t tx_max_ms = 0;"),
    ("""    if (last_ingest_us != 0) {
        uint32_t gap = (uint32_t) (now - last_ingest_us);""",
     """    if (last_ingest_us != 0 && last_ingest_us >= ingest_window_start_us) {
        uint32_t gap = (uint32_t) (now - last_ingest_us);"""),
    ("""    if (in_moved) {
        ble_last_in_us = now_us;
    }""",
     """    if (in_moved) {
        ble_last_in_us = now_us;
        if (connected && ever && tx_ms != 0xFFFFFFFFu && tx_ms > tx_max_ms) {
            tx_max_ms = tx_ms;
        }
    }"""),
    ("tx=%ums in=%u gmax=%ums", "tx=%ums omax=%ums in=%u gmax=%ums"),
    ("""                              (unsigned) h.disc_reason, (unsigned) tx_ms,
                              (unsigned) in_delta, (unsigned) gmax_ms, (unsigned) lps,""",
     """                              (unsigned) h.disc_reason, (unsigned) tx_ms,
                              (unsigned) omax_ms,
                              (unsigned) in_delta, (unsigned) gmax_ms, (unsigned) lps,"""),
    ("        ble_hb_in = count_ingest;",
     "        const uint32_t omax_ms = tx_max_ms;\n"
     "        tx_max_ms = 0;\n"
     "        ingest_window_start_us = now_us;\n"
     "        ingest_gap_max_us = 0;\n"
     "        ble_hb_in = count_ingest;"),
])

# --- burst (詰め込み送信) / lat (送信許可待ち) の計装 ----------------------
patch(WT + '/firmware/src/ble_hid.h', [
    ("    uint32_t disc;       // 切断イベントの累計",
     "    uint32_t disc;       // 切断イベントの累計\n"
     "    uint32_t burst;      // 2ms 未満で連続送信した回数 (詰め込み指標)\n"
     "    uint32_t lat_max_ms; // 送信許可要求 -> 許可までの最大待ち (ms)"),
    ("bool ble_hid_is_pairing(void);",
     "bool ble_hid_is_pairing(void);\nvoid ble_hid_reset_lat_max(void);"),
])
patch(WT + '/firmware/src/ble_hid.cc', [
    ("static volatile uint32_t health_blocked = 0;",
     "static volatile uint32_t health_blocked = 0;\n"
     "static volatile uint32_t health_burst = 0;\n"
     "static volatile uint64_t can_send_req_us = 0;\n"
     "static volatile uint32_t health_lat_max_ms = 0;\n\n"
     "void ble_hid_reset_lat_max(void) { health_lat_max_ms = 0; }"),
    ("    out->disc = health_disc;",
     "    out->burst = health_burst;\n"
     "    out->lat_max_ms = health_lat_max_ms;\n"
     "    out->disc = health_disc;"),
    ("""        if (last_send_us != 0 && (now_us - last_send_us) >= 10000000ULL) {""",
     """        if (last_send_us != 0 && (now_us - last_send_us) < 2000ULL) {
            health_burst++;
        }
        if (last_send_us != 0 && (now_us - last_send_us) >= 10000000ULL) {"""),
    ("""        uint8_t req_err = hids_device_request_can_send_now_event(con_handle);
        if (req_err != ERROR_CODE_SUCCESS) {
            ble_can_send = true;
            btstack_run_loop_remove_timer(&can_send_timeout_timer);
        }""",
     """        can_send_req_us = time_us_64();
        uint8_t req_err = hids_device_request_can_send_now_event(con_handle);
        if (req_err != ERROR_CODE_SUCCESS) {
            can_send_req_us = 0;
            ble_can_send = true;
            btstack_run_loop_remove_timer(&can_send_timeout_timer);
        }"""),
    ("""                case HIDS_SUBEVENT_CAN_SEND_NOW: {
                    consecutive_can_send_timeouts = 0;
                    ble_can_send = true;""",
     """                case HIDS_SUBEVENT_CAN_SEND_NOW: {
                    consecutive_can_send_timeouts = 0;
                    ble_can_send = true;
                    if (can_send_req_us != 0) {
                        uint32_t d = (uint32_t) ((time_us_64() - can_send_req_us) / 1000ULL);
                        if (d > health_lat_max_ms) health_lat_max_ms = d;
                        can_send_req_us = 0;
                    }"""),
])
patch(WT + '/firmware/src/remote_log.cc', [
    ("static uint32_t ble_hb_in = 0;",
     "static uint32_t ble_hb_in = 0;\nstatic uint32_t ble_hb_burst = 0;"),
    ("        const uint32_t in_delta = count_ingest - ble_hb_in;",
     "        const uint32_t in_delta = count_ingest - ble_hb_in;\n"
     "        const uint32_t burst_delta = h.burst - ble_hb_burst;"),
    ("        const uint32_t omax_ms = tx_max_ms;",
     "        const uint32_t omax_ms = tx_max_ms;\n"
     "        const uint32_t lat_ms = h.lat_max_ms;"),
    ("        ble_hb_in = count_ingest;",
     "        ble_hb_in = count_ingest;\n"
     "        ble_hb_burst = h.burst;\n"
     "        ble_hid_reset_lat_max();"),
    ("tx=%ums omax=%ums in=%u gmax=%ums", "tx=%ums omax=%ums lat=%ums burst=%u in=%u gmax=%ums"),
    ("""                              (unsigned) omax_ms,""",
     """                              (unsigned) omax_ms,
                              (unsigned) lat_ms,
                              (unsigned) burst_delta,"""),
])

# --- スパイクを時刻付きで記録 (IHGAP / SENDGAP / LATGAP) -------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("static uint32_t tx_max_ms = 0;",
     "static uint32_t tx_max_ms = 0;\n"
     "static uint64_t last_ihgap_us = 0;\n"
     "static uint64_t last_shgap_us = 0;\n"
     "static bool ble_recent_input = false;"),
    ("""        if (gap > ingest_gap_max_us) {
            ingest_gap_max_us = gap;
        }""",
     """        if (gap > ingest_gap_max_us) {
            ingest_gap_max_us = gap;
        }
        if (gap >= 100000u && ble_recent_input && (now - last_ihgap_us) >= 1000000ULL) {
            last_ihgap_us = now;
            remote_log_eventf("BT IHGAP ms=%u", (unsigned) (gap / 1000u));
        }"""),
    ("""    if (in_moved) {
        ble_last_in_us = now_us;
        if (connected && ever && tx_ms != 0xFFFFFFFFu && tx_ms > tx_max_ms) {
            tx_max_ms = tx_ms;
        }
    }""",
     """    if (in_moved) {
        ble_recent_input = true;
        ble_last_in_us = now_us;
        if (connected && ever && tx_ms != 0xFFFFFFFFu && tx_ms > tx_max_ms) {
            tx_max_ms = tx_ms;
        }
        if (connected && ever && tx_ms >= 100u && (now_us - last_shgap_us) >= 1000000ULL) {
            last_shgap_us = now_us;
            remote_log_eventf("BT SENDGAP ms=%u", (unsigned) tx_ms);
        }
    }"""),
    ("""    if (ble_stall_since_us != 0 &&
        (now_us - ble_last_in_us) > (uint64_t) RLOG_BLE_STALL_MS * 1000ULL) {""",
     """    if (ble_last_in_us != 0 && (now_us - ble_last_in_us) > 2000000ULL) {
        ble_recent_input = false;
    }
    if (ble_stall_since_us != 0 &&
        (now_us - ble_last_in_us) > (uint64_t) RLOG_BLE_STALL_MS * 1000ULL) {"""),
])
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""                    if (can_send_req_us != 0) {
                        uint32_t d = (uint32_t) ((time_us_64() - can_send_req_us) / 1000ULL);
                        if (d > health_lat_max_ms) health_lat_max_ms = d;
                        can_send_req_us = 0;
                    }""",
     """                    if (can_send_req_us != 0) {
                        uint32_t d = (uint32_t) ((time_us_64() - can_send_req_us) / 1000ULL);
                        if (d > health_lat_max_ms) health_lat_max_ms = d;
                        can_send_req_us = 0;
                        if (d >= 50u) {
                            static uint64_t last_latgap_us = 0;
                            uint64_t t = time_us_64();
                            if ((t - last_latgap_us) >= 1000000ULL) {
                                last_latgap_us = t;
                                remote_log_eventf("BT LATGAP ms=%u", (unsigned) d);
                            }
                        }
                    }"""),
])

# --- スパイクは連続操作中だけ -------------------------------------------------
patch(WT + '/firmware/src/remote_log.cc', [
    ("static bool ble_recent_input = false;",
     "static bool ble_recent_input = false;\n"
     "static uint32_t in_per_sec_mark = 0;\n"
     "static uint64_t dense_until_us = 0;"),
    ("        if (gap >= 100000u && ble_recent_input && (now - last_ihgap_us) >= 1000000ULL) {",
     "        if (gap >= 100000u && now < dense_until_us && (now - last_ihgap_us) >= 1000000ULL) {"),
    ("        if (connected && ever && tx_ms >= 100u && (now_us - last_shgap_us) >= 1000000ULL) {",
     "        if (connected && ever && tx_ms >= 100u && now_us < dense_until_us && (now_us - last_shgap_us) >= 1000000ULL) {"),
    ("""    if (in_moved) {
        ble_recent_input = true;""",
     """    {
        const uint32_t in_sec = in_now - in_per_sec_mark;
        in_per_sec_mark = in_now;
        if (in_sec >= 10) {
            dense_until_us = now_us + 1500000ULL;
        }
    }
    if (in_moved) {
        ble_recent_input = true;"""),
])

# --- マウス入力だけを数える (キーボードの打鍵間隔を穴と誤認しない) -----------
patch(WT + '/firmware/src/remapper.cc', [
    ("uint8_t or_items = 0;",
     "uint8_t or_items = 0;\nvolatile uint8_t last_ingest_protocol = 0;"),
])
patch(WT + '/firmware/src/remapper.h', [
    ("void read_report(bool* new_report, bool* tick);",
     "void read_report(bool* new_report, bool* tick);\nextern volatile uint8_t last_ingest_protocol;"),
])
patch(WT + '/firmware/src/remapper_single.cc', [
    ("""        reports_received = true;""",
     """        reports_received = true;
        last_ingest_protocol = tuh_hid_interface_protocol(dev_addr, instance);"""),
])
patch(WT + '/firmware/src/remote_log.cc', [
    ('#include "remote_log.h"', '#include "remote_log.h"\n#include "remapper.h"'),
    ("static uint32_t ingest_gap_max_us = 0;",
     "static uint32_t ingest_gap_max_us = 0;\n"
     "static uint64_t last_mouse_ingest_us = 0;\n"
     "static uint32_t mouse_gap_max_us = 0;\n"
     "static uint32_t mouse_ingest_count = 0;"),
    ("""        if (gap >= 100000u && now < dense_until_us && (now - last_ihgap_us) >= 1000000ULL) {
            last_ihgap_us = now;
            remote_log_eventf("BT IHGAP ms=%u", (unsigned) (gap / 1000u));
        }
    }""",
     """    }
    if (last_ingest_protocol == 2 && last_mouse_ingest_us != 0) {
        uint32_t mgap = (uint32_t) (now - last_mouse_ingest_us);
        if (mgap > mouse_gap_max_us) {
            mouse_gap_max_us = mgap;
        }
        if (mgap >= 100000u && now < dense_until_us && (now - last_ihgap_us) >= 1000000ULL) {
            last_ihgap_us = now;
            remote_log_eventf("BT IHGAP ms=%u", (unsigned) (mgap / 1000u));
        }
    }
    if (last_ingest_protocol == 2) {
        last_mouse_ingest_us = now;
        mouse_ingest_count++;
    }"""),
    ("        const uint32_t gmax_ms = (in_delta != 0) ? (ingest_gap_max_us / 1000u) : 0;",
     "        const uint32_t gmax_ms = mouse_gap_max_us / 1000u;"),
    ("        const uint32_t in_sec = in_now - in_per_sec_mark;\n        in_per_sec_mark = in_now;",
     "        const uint32_t in_sec = mouse_ingest_count - in_per_sec_mark;\n        in_per_sec_mark = mouse_ingest_count;"),
    ("        ingest_gap_max_us = 0;\n        loop_gap_max_us = 0;",
     "        ingest_gap_max_us = 0;\n        mouse_gap_max_us = 0;\n        loop_gap_max_us = 0;"),
])

# --- マウス判定をデスクリプタ由来にする + 放置後の空白を穴に数えない ---------
patch(WT + '/firmware/src/globals.h', [
    ("extern std::unordered_map<uint16_t, bool> has_report_id_theirs;  // dev_addr+interface -> bool",
     "extern std::unordered_map<uint16_t, bool> has_report_id_theirs;  // dev_addr+interface -> bool\n"
     "extern std::unordered_map<uint16_t, bool> itf_is_pointer_theirs;"),
])
patch(WT + '/firmware/src/globals.cc', [
    ("std::unordered_map<uint16_t, bool> has_report_id_theirs;",
     "std::unordered_map<uint16_t, bool> has_report_id_theirs;\n"
     "std::unordered_map<uint16_t, bool> itf_is_pointer_theirs;"),
])
patch(WT + '/firmware/src/descriptor_parser.cc', [
    ('#include "remapper.h"', '#include "remapper.h"\n#include "remote_log.h"'),
    ("    add_synthetic_dpad_usages(their_usages[interface]);\n",
     "    add_synthetic_dpad_usages(their_usages[interface]);\n"
     "\n"
     "    {\n"
     "        bool pointer = false;\n"
     "        for (auto const& [report_id, usage_map] : their_usages[interface]) {\n"
     "            if (usage_map.count(0x00010030u) != 0) {\n"
     "                pointer = true;\n"
     "                break;\n"
     "            }\n"
     "        }\n"
     "        itf_is_pointer_theirs[interface] = pointer;\n"
     "        remote_log_eventf(\"ITF if=%04X ptr=%u\", interface, pointer ? 1 : 0);\n"
     "    }\n"),
])
patch(WT + '/firmware/src/remapper_single.cc', [
    ('#include "descriptor_parser.h"', '#include "descriptor_parser.h"\n#include "globals.h"'),
    ("        last_ingest_protocol = tuh_hid_interface_protocol(dev_addr, instance);",
     "        {\n"
     "            uint16_t itf = (uint16_t) ((dev_addr << 8) | instance);\n"
     "            auto it = itf_is_pointer_theirs.find(itf);\n"
     "            bool ptr = (it != itf_is_pointer_theirs.end()) && it->second;\n"
     "            last_ingest_protocol = (ptr || tuh_hid_interface_protocol(dev_addr, instance) == 2) ? 2 : 1;\n"
     "        }"),
])
patch(WT + '/firmware/src/remote_log.cc', [
    ("        if (mgap > mouse_gap_max_us) {\n            mouse_gap_max_us = mgap;\n        }",
     "        if (mgap < 5000000u && mgap > mouse_gap_max_us) {\n            mouse_gap_max_us = mgap;\n        }"),
    ("if (mgap >= 100000u && now < dense_until_us",
     "if (mgap >= 100000u && mgap < 5000000u && now < dense_until_us"),
])

# --- 送信が黙って捨てられた理由 / トランスポート切替 / 大きいデルタ ------------
patch(WT + '/firmware/src/ble_hid.h', [
    ("    uint8_t disc_reason;",
     "    uint32_t sk_state;\n"
     "    uint32_t sk_enc;\n"
     "    uint32_t sk_ready;\n"
     "    uint8_t flags;\n"
     "    uint8_t disc_reason;"),
])
patch(WT + '/firmware/src/ble_hid.cc', [
    ("static volatile uint32_t health_blocked = 0;",
     "static volatile uint32_t health_blocked = 0;\n"
     "static volatile uint32_t health_skip_state = 0;\n"
     "static volatile uint32_t health_skip_enc = 0;\n"
     "static volatile uint32_t health_skip_ready = 0;"),
    ("        return;\n    }\n\n    // 【BL-15】",
     "        health_skip_state++;\n        return;\n    }\n\n    // 【BL-15】"),
    ("    if (!ble_encrypted) return;",
     "    if (!ble_encrypted) {\n        health_skip_enc++;\n        return;\n    }"),
    ("    if (report_id == 2 && !ble_kbd_ready) return;",
     "    if (report_id == 2 && !ble_kbd_ready) {\n        health_skip_ready++;\n        return;\n    }"),
    ("    if (report_id == 1 && !ble_mouse_ready) return;",
     "    if (report_id == 1 && !ble_mouse_ready) {\n        health_skip_ready++;\n        return;\n    }"),
    ("    if (report_id == 3 && !ble_consumer_ready) return;",
     "    if (report_id == 3 && !ble_consumer_ready) {\n        health_skip_ready++;\n        return;\n    }"),
    ("    out->last_ok_us = health_last_ok_us;",
     "    out->last_ok_us = health_last_ok_us;\n"
     "    out->sk_state = health_skip_state;\n"
     "    out->sk_enc = health_skip_enc;\n"
     "    out->sk_ready = health_skip_ready;\n"
     "    out->flags = (uint8_t) ((current_state == BLE_STATE_CONNECTED ? 0x01 : 0) |\n"
     "                            (ble_encrypted ? 0x02 : 0) |\n"
     "                            (ble_mouse_ready ? 0x04 : 0) |\n"
     "                            (ble_kbd_ready ? 0x08 : 0) |\n"
     "                            (ble_consumer_ready ? 0x10 : 0) |\n"
     "                            (health_tx_stalled ? 0x20 : 0) |\n"
     "                            (dormant_retry ? 0x40 : 0));"),
    ('        printf("[BT] Active transport changed: %s\\r\\n", curr_ble_connected ? "BLE" : "USB");',
     '        printf("[BT] Active transport changed: %s\\r\\n", curr_ble_connected ? "BLE" : "USB");\n'
     '        remote_log_eventf("BT XPORT ble=%u", curr_ble_connected ? 1 : 0);'),
    ("""    if (report_id == 1 && report_len >= 5) {
        last_mouse_pace_us = time_us_64();
        last_mouse_buttons = report_data[0];
    }""",
     """    if (report_id == 1 && report_len >= 5) {
        const uint64_t prev_pace_us = last_mouse_pace_us;
        last_mouse_pace_us = time_us_64();
        last_mouse_buttons = report_data[0];
        static uint64_t last_bigdx_us = 0;
        int32_t dx = (int16_t) (report_data[1] | (report_data[2] << 8));
        int32_t dy = (int16_t) (report_data[3] | (report_data[4] << 8));
        const uint64_t now_us = time_us_64();
        if ((dx >= 40 || dx <= -40 || dy >= 40 || dy <= -40) &&
            prev_pace_us != 0 && (now_us - prev_pace_us) >= 100000ULL &&
            (now_us - last_bigdx_us) >= 1000000ULL) {
            last_bigdx_us = now_us;
            remote_log_eventf("BT BIGDX dx=%d dy=%d", (int) dx, (int) dy);
        }
    }"""),
])
patch(WT + '/firmware/src/remote_log.cc', [
    ('lat=%ums burst=%u in=%u gmax=%ums lps=%u',
     'lat=%ums burst=%u in=%u gmax=%ums sk=%u/%u/%u fl=0x%02X lps=%u'),
    ("                              (unsigned) burst_delta,\n                              (unsigned) in_delta, (unsigned) gmax_ms, (unsigned) lps,",
     "                              (unsigned) burst_delta,\n"
     "                              (unsigned) in_delta, (unsigned) gmax_ms,\n"
     "                              (unsigned) h.sk_state, (unsigned) h.sk_enc, (unsigned) h.sk_ready,\n"
     "                              (unsigned) h.flags, (unsigned) lps,"),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ("        if (connected && ever && tx_ms != 0xFFFFFFFFu && tx_ms > tx_max_ms) {",
     "        if (connected && ever && tx_ms != 0xFFFFFFFFu && tx_ms < 5000u && tx_ms > tx_max_ms) {"),
])
# --- 1 レポートあたりの最大移動量 (dmax) --------------------------------------
patch(WT + '/firmware/src/ble_hid.h', [
    ("    uint32_t lat_max_ms;",
     "    uint32_t lat_max_ms;\n    uint32_t dmax;"),
    ("void ble_hid_reset_lat_max(void);",
     "void ble_hid_reset_lat_max(void);\nvoid ble_hid_reset_dmax(void);"),
])
patch(WT + '/firmware/src/ble_hid.cc', [
    ("void ble_hid_reset_lat_max(void) { health_lat_max_ms = 0; }",
     "static volatile uint32_t health_dmax = 0;\n"
     "void ble_hid_reset_lat_max(void) { health_lat_max_ms = 0; }\n"
     "void ble_hid_reset_dmax(void) { health_dmax = 0; }"),
    ("    out->lat_max_ms = health_lat_max_ms;",
     "    out->lat_max_ms = health_lat_max_ms;\n    out->dmax = health_dmax;"),
    ("        int32_t dy = (int16_t) (report_data[3] | (report_data[4] << 8));\n        const uint64_t now_us = time_us_64();",
     "        int32_t dy = (int16_t) (report_data[3] | (report_data[4] << 8));\n"
     "        const uint64_t now_us = time_us_64();\n"
     "        {\n"
     "            uint32_t d = (uint32_t) ((dx < 0 ? -dx : dx) + (dy < 0 ? -dy : dy));\n"
     "            if (d > health_dmax) health_dmax = d;\n"
     "        }"),
])
patch(WT + '/firmware/src/remote_log.cc', [
    ('gmax=%ums sk=%u/%u/%u fl=0x%02X lps=%u', 'gmax=%ums dmax=%u sk=%u/%u/%u fl=0x%02X lps=%u'),
    ("                              (unsigned) in_delta, (unsigned) gmax_ms,\n                              (unsigned) h.sk_state,",
     "                              (unsigned) in_delta, (unsigned) gmax_ms, (unsigned) h.dmax,\n                              (unsigned) h.sk_state,"),
    ("        ble_hid_reset_lat_max();",
     "        ble_hid_reset_lat_max();\n        ble_hid_reset_dmax();"),
])

# --- oled.cc: スクリーンセーバー段階のログ (2026-10-31) ---------------------
# 「操作中に一瞬 1 行だけの表示になる」報告の切り分け用。
# 段階 (0=通常 1=減光 2=ロゴ) が変わった瞬間だけログに出す
patch(WT + '/firmware/src/oled.cc', [
    ('static uint32_t last_activity_ms = 0;',
     'static uint32_t last_activity_ms = 0;\n'
     '// スクリーンセーバーの段階 (0=通常 1=減光 2=ロゴ)。遷移した瞬間だけログに出す\n'
     'static int oled_ss_stage = -1;'),
    ('        in_screensaver = true;\n',
     '        in_screensaver = true;\n'
     '        if (oled_ss_stage != 2) {\n'
     '            oled_ss_stage = 2;\n'
     '            remote_log_eventf("OLED SS stage=2 idle=%us", (unsigned) (idle_ms / 1000));\n'
     '        }\n'),
    ('        in_screensaver = false;\n'
     '    } else {\n'
     '        // Stage 0: 通常輝度 (Contrast: 0x8F)\n'
     '        if (current_contrast != 0x8F) {\n'
     '            current_contrast = 0x8F;\n'
     '            ssd1306_set_contrast(current_contrast);\n'
     '        }\n'
     '        in_screensaver = false;\n',
     '        if (oled_ss_stage != 1) {\n'
     '            oled_ss_stage = 1;\n'
     '            remote_log_eventf("OLED SS stage=1 idle=%us", (unsigned) (idle_ms / 1000));\n'
     '        }\n'
     '        in_screensaver = false;\n'
     '    } else {\n'
     '        // Stage 0: 通常輝度 (Contrast: 0x8F)\n'
     '        if (current_contrast != 0x8F) {\n'
     '            current_contrast = 0x8F;\n'
     '            ssd1306_set_contrast(current_contrast);\n'
     '        }\n'
     '        if (oled_ss_stage != 0) {\n'
     '            oled_ss_stage = 0;\n'
     '            remote_log_eventf("OLED SS stage=0 idle=%us", (unsigned) (idle_ms / 1000));\n'
     '        }\n'
     '        in_screensaver = false;\n'),
])


# --- 2026-10-31: P0 観測 (clat/st/cu/aclrun/cpd) + 0x57 監視の作り直し ---
patch(WT + '/firmware/src/ble_hid.h', [
    ('    uint8_t disc_reason; // 直近の HCI 切断理由\n    uint64_t last_ok_us; // 最後に受理された通知の時刻 (0 = まだ)',
     '    uint8_t disc_reason; // 直近の HCI 切断理由\n    // 2026-10-31 追加: 「送信レートが落ちる」原因を推測でなく数値で見るため\n    uint16_t clat;       // 実際に適用されている connection latency\n    uint16_t st;         // supervision timeout (10ms 単位)\n    uint32_t cu;         // Connection Update Complete の受信回数\n    uint32_t acl_run;    // 連続 0x57 の回数 (成功で 0 に戻る)\n    uint64_t last_ok_us; // 最後に受理された通知の時刻 (0 = まだ)'),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile bool health_tx_stalled = false;',
     'static volatile bool health_tx_stalled = false;\n// 連続 0x57 の回数 (送信成功で 0 に戻す)。タイマー再アームに依存せず膠着を数える\nstatic volatile uint16_t health_acl_run = 0;\n// 「クレジットが返らない」と判断して送信を絞っている状態 (1 秒に 1 回だけ試す)\nstatic volatile bool credit_stall = false;\nstatic uint64_t credit_stall_next_probe_us = 0;\n// Connection Update Complete の受信回数\nstatic volatile uint32_t conn_update_count = 0;'),
    ('    out->burst = health_burst;\n    out->lat_max_ms = health_lat_max_ms;',
     '    out->burst = health_burst;\n    out->clat = ble_conn_latency;\n    out->st = ble_conn_timeout;\n    out->cu = conn_update_count;\n    out->acl_run = health_acl_run;\n    out->lat_max_ms = health_lat_max_ms;'),
    ('                ble_conn_interval = interval;\n                ble_conn_latency = latency;\n                ble_conn_timeout = timeout;',
     '                ble_conn_interval = interval;\n                ble_conn_latency = latency;\n                ble_conn_timeout = timeout;\n                conn_update_count++;'),
    ('        // 2回連続（4秒間）完了通知が途絶えた場合はBTstack/CYW43バッファの完全膠着と判定\n        // ゾンビ状態での永久停止を防ぎ、クリーンに切断して自動再接続シーケンスへ移行\n        if (consecutive_can_send_timeouts >= 2) {\n            printf("[BT] CRITICAL: BLE transmission deadlocked for 4000ms. Forcing link disconnect & clean recovery.\\r\\n");\n            remote_log_eventf("FLOWCTL-DEADLOCK force-disc");\n            consecutive_can_send_timeouts = 0;\n            ble_can_send = true;\n            gap_disconnect(con_handle);\n            return;\n        }\n\n        ble_can_send = true;\n        hids_device_request_can_send_now_event(con_handle);',
     '        // 【2026-10-31 変更】以前は 2 回連続 (4 秒) で gap_disconnect していたが、\n        // 膠着時は切断コマンド自体がチップに届かず、生きているリンクを壊すだけだった。\n        // ホストのスリープ中も同じ症状になるため、切断はしない。\n        // 3 回目 (6 秒) で「クレジットが返らない」と判断し、送信を 1 秒 1 回の\n        // プローブに絞る (0x57 の洪水を止めてチップとホストに休ませる)\n        if (consecutive_can_send_timeouts >= 3 && !credit_stall) {\n            credit_stall = true;\n            credit_stall_next_probe_us = time_us_64() + 1000000ULL;\n            remote_log_eventf("BT CREDIT-STALL start aclrun=%u acl=%u",\n                              (unsigned) health_acl_run, (unsigned) health_acl_full);\n        }\n\n        ble_can_send = true;\n        hids_device_request_can_send_now_event(con_handle);'),
    ('    if (!ble_can_send) {\n        health_blocked++; // フロー制御待ちで捨てた (ウェッジ時に増える)\n        return;\n    }',
     '    if (!ble_can_send) {\n        health_blocked++; // フロー制御待ちで捨てた (ウェッジ時に増える)\n        return;\n    }\n    if (credit_stall) {\n        // クレジットが返らない間は 1 秒に 1 回だけ試す。0x57 の連打を止める\n        uint64_t nowp = time_us_64();\n        if (nowp < credit_stall_next_probe_us) {\n            health_blocked++;\n            return;\n        }\n        credit_stall_next_probe_us = nowp + 1000000ULL;\n    }'),
    ('        last_send_us = now_us;\n        health_ok++;\n        health_last_ok_us = now_us;',
     '        last_send_us = now_us;\n        health_ok++;\n        health_last_ok_us = now_us;\n        health_acl_run = 0; // 通ったので連続 0x57 は途切れた'),
    ('            health_tx_stalled = false;\n        } else if (connected_now',
     '            health_tx_stalled = false;\n            credit_stall = false; // クレジットが戻った\n        } else if (connected_now'),
    ('            connected_since_us = now_us;\n        }',
     '            connected_since_us = now_us;\n            credit_stall = false;\n            consecutive_can_send_timeouts = 0;\n        }'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('BLE-HB ci=%u ok=%u blk=%u acl=%u cp=%u/%u disc=%u rs=0x%02X tx=%ums omax=%ums lat=%ums burst=%u in=%u gmax=%ums dmax=%u sk=%u/%u/%u fl=0x%02X lps=%u lmax=%ums rtt=%ums rmax=%ums u=%u/%u sus=%u",',
     'BLE-HB ci=%u ok=%u blk=%u acl=%u cp=%u/%u disc=%u rs=0x%02X tx=%ums omax=%ums lat=%ums burst=%u in=%u gmax=%ums dmax=%u sk=%u/%u/%u fl=0x%02X lps=%u lmax=%ums rtt=%ums rmax=%ums u=%u/%u sus=%u clat=%u st=%u cu=%u aclrun=%u cpd=%u",'),
    ('                              (unsigned) h.flags, (unsigned) lps,\n                              (unsigned) lmax_ms, (unsigned) rtt_ms, (unsigned) rmax_ms,\n                              (unsigned) usb_mounted, (unsigned) usb_ready, (unsigned) usb_susp);',
     '                              (unsigned) h.flags, (unsigned) lps,\n                              (unsigned) lmax_ms, (unsigned) rtt_ms, (unsigned) rmax_ms,\n                              (unsigned) usb_mounted, (unsigned) usb_ready, (unsigned) usb_susp,\n                              // 2026-10-31: レート低下の原因を数値で見る\n                              (unsigned) h.clat, (unsigned) h.st, (unsigned) h.cu,\n                              (unsigned) h.acl_run, (unsigned) cp_packets_delta);'),
    ('        const uint32_t in_delta = count_ingest - ble_hb_in;\n        const uint32_t burst_delta = h.burst - ble_hb_burst;',
     '        const uint32_t in_delta = count_ingest - ble_hb_in;\n        const uint32_t burst_delta = h.burst - ble_hb_burst;\n        // クレジット返却 (Completed Packets) の増分。0 のままならコントローラが\n        // 完了通知を返していない = 膠着の直接証拠 (2026-10-31)\n        static uint32_t ble_hb_cp_packets = 0;\n        const uint32_t cp_packets_delta = h.cp_packets - ble_hb_cp_packets;\n        ble_hb_cp_packets = h.cp_packets;'),
])

# --- 2026-10-31: P1/P2 表示の入れ替え (物理配線) ---
patch(WT + '/firmware/src/oled.cc', [
    ('    static char prev_p1[4] = "";\n    static char prev_p2[4] = "";\n    if (strncmp(prev_p1, p1_dev, 3) != 0 || strncmp(prev_p2, p2_dev, 3) != 0) {\n        strncpy(prev_p1, p1_dev, sizeof(prev_p1));\n        strncpy(prev_p2, p2_dev, sizeof(prev_p2));\n        printf("[USB] Ports updated -> P1:%s, P2:%s (count=%d, p1_pin=%d, p2_pin=%d)\\r\\n",\n               p1_dev, p2_dev, mounted_count, port1_phys, port2_phys);\n    }\n\n    oled_set_usb_port(0, p1_dev);\n    oled_set_usb_port(1, p2_dev);',
     '    // 物理配線の都合で基板上の P1/P2 が入れ替わっている (2026-10-31 ルディ指示)。\n    // 検出した実ポートと表示ラベルの対応をここで交換する。0 で基板シルク通りに戻る\n#ifndef OLED_USB_LABEL_SWAP\n#define OLED_USB_LABEL_SWAP 1\n#endif\n    const char* disp_p1 = p1_dev;\n    const char* disp_p2 = p2_dev;\n#if OLED_USB_LABEL_SWAP\n    disp_p1 = p2_dev;\n    disp_p2 = p1_dev;\n#endif\n\n    static char prev_p1[4] = "";\n    static char prev_p2[4] = "";\n    if (strncmp(prev_p1, disp_p1, 3) != 0 || strncmp(prev_p2, disp_p2, 3) != 0) {\n        strncpy(prev_p1, disp_p1, sizeof(prev_p1));\n        strncpy(prev_p2, disp_p2, sizeof(prev_p2));\n        printf("[USB] Ports updated -> P1:%s, P2:%s (count=%d, p1_pin=%d, p2_pin=%d)\\r\\n",\n               disp_p1, disp_p2, mounted_count, port1_phys, port2_phys);\n    }\n\n    oled_set_usb_port(0, disp_p1);\n    oled_set_usb_port(1, disp_p2);'),
])

# --- 2026-10-31: 接続パラメータを Apple 準拠 (12,12,0,400) へ ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('                // ホスト側が省電力（スレーブラテンシ > 0）を適用してきた場合、\n                // マウス操作の追従性を保つために低遅延パラメータ (latency=0) の再適用を要求\n                static uint32_t last_param_reassert_ms = 0;\n                uint32_t now = to_ms_since_boot(get_absolute_time());\n                if (latency > 0 && (now - last_param_reassert_ms > 10000)) {\n                    last_param_reassert_ms = now;\n                    printf("[BT] Host set latency=%d. Re-requesting low-latency parameters (latency=0)...\\r\\n", latency);\n                    gap_request_connection_parameter_update(con_handle, 9, 12, 0, 400);\n                }',
     '                // 【2026-10-31 変更】要求値を Apple の一般則に合わせる。\n                // 旧値 (9, 12, 0, 400) は Min + 15 > Max で規則違反のため macOS に\n                // 丸ごと無視され、ホスト既定の (12, 4, 100) = interval 15ms /\n                // latency 4 / supervision timeout 1 秒 を押し付けられていた。\n                // timeout 1 秒は電波の乱れで rs=0x08 切断になる主因。Min = Max = 15ms で出し直す\n                static uint32_t last_param_reassert_ms = 0;\n                uint32_t now = to_ms_since_boot(get_absolute_time());\n                if ((latency > 0 || ble_conn_timeout < 400) &&\n                    (now - last_param_reassert_ms > 30000)) {\n                    last_param_reassert_ms = now;\n                    printf("[BT] Host set latency=%d timeout=%dms. Re-requesting 15ms/0/4s...\\r\\n",\n                           latency, ble_conn_timeout * 10);\n                    remote_log_eventf("BT PARAM-REQ ci=12 lat=0 to=4000 (host lat=%d to=%dms)",\n                                      latency, ble_conn_timeout * 10);\n                    gap_request_connection_parameter_update(con_handle, 12, 12, 0, 400);\n                }'),
    ('                printf("[BT] Connection parameters updated: interval=%.2fms, latency=%d, timeout=%dms\\r\\n",\n                       interval * 1.25f, latency, timeout * 10);',
     '                printf("[BT] Connection parameters updated: interval=%.2fms, latency=%d, timeout=%dms\\r\\n",\n                       interval * 1.25f, latency, timeout * 10);\n                remote_log_eventf("BT PARAM ci=%u lat=%u st=%u n=%u",\n                                  (unsigned) interval, (unsigned) latency,\n                                  (unsigned) timeout, (unsigned) conn_update_count);'),
])

# --- 2026-10-31: OLED の idle 負値クランプ + 接続パラメータ再要求を周期側へ ---
patch(WT + '/firmware/src/oled.cc', [
    ('    uint32_t now_ms = (uint32_t)(now_us / 1000);\n    uint32_t idle_ms = now_ms - last_activity_ms;',
     '    uint32_t now_ms = (uint32_t)(now_us / 1000);\n    // last_activity_ms は Core 0 (入力・USB 送信・BLE 送信) が更新する。Core 1 で\n    // 動くこのタスクが now_us を取った後に更新されると差分が負になり、\n    // 4,294,967 秒という巨大な idle になる。するとスクリーンセーバーが誤発動し、\n    // 1 秒ごとに「減光/アニメ → 通常 → 減光」を繰り返して画面がちらつく\n    // (2026-10-31 実機: OLED SS stage=2 idle=4294967s と stage=0 の交互出力)。\n    // 負は「たった今操作された」として 0 に丸める\n    int32_t idle_signed_ms = (int32_t)(now_ms - last_activity_ms);\n    uint32_t idle_ms = (idle_signed_ms < 0) ? 0u : (uint32_t) idle_signed_ms;'),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ('                // 【2026-10-31 変更】要求値を Apple の一般則に合わせる。\n                // 旧値 (9, 12, 0, 400) は Min + 15 > Max で規則違反のため macOS に\n                // 丸ごと無視され、ホスト既定の (12, 4, 100) = interval 15ms /\n                // latency 4 / supervision timeout 1 秒 を押し付けられていた。\n                // timeout 1 秒は電波の乱れで rs=0x08 切断になる主因。Min = Max = 15ms で出し直す\n                static uint32_t last_param_reassert_ms = 0;\n                uint32_t now = to_ms_since_boot(get_absolute_time());\n                if ((latency > 0 || ble_conn_timeout < 400) &&\n                    (now - last_param_reassert_ms > 30000)) {\n                    last_param_reassert_ms = now;\n                    printf("[BT] Host set latency=%d timeout=%dms. Re-requesting 15ms/0/4s...\\r\\n",\n                           latency, ble_conn_timeout * 10);\n                    remote_log_eventf("BT PARAM-REQ ci=12 lat=0 to=4000 (host lat=%d to=%dms)",\n                                      latency, ble_conn_timeout * 10);\n                    gap_request_connection_parameter_update(con_handle, 12, 12, 0, 400);\n                }',
     '                // 【2026-10-31】ここでは要求しない。このハンドラは「更新が来た時」しか\n                // 走らないため、ホストが既定値を押し付けた直後に 1 回試すだけで、\n                // 以後は二度と機会が無い (実測: wake39 で PARAM-REQ が 0 件)。\n                // 再要求は周期側 (ble_hid_poll) に移した。ここは結果の記録のみ'),
    ('        static bool was_connected = false;\n        static uint64_t cooldown_until_us = 0;\n        static uint64_t connected_since_us = 0;',
     '        static bool was_connected = false;\n        static uint64_t cooldown_until_us = 0;\n        static uint64_t connected_since_us = 0;\n        static uint8_t param_req_count = 0;\n        static uint64_t last_param_req_us = 0;'),
    ('            connected_since_us = now_us;\n            credit_stall = false;\n            consecutive_can_send_timeouts = 0;\n        }\n        was_connected = connected_now;',
     '            connected_since_us = now_us;\n            credit_stall = false;\n            consecutive_can_send_timeouts = 0;\n            param_req_count = 0;\n            last_param_req_us = now_us;\n        }\n        was_connected = connected_now;'),
    ('            hci_power_control(HCI_POWER_OFF);\n            return;\n        }\n    }',
     '            hci_power_control(HCI_POWER_OFF);\n            return;\n        }\n\n        // 【2026-10-31】接続パラメータの再要求。ホスト (macOS) は既定の\n        // (12, 4, 100) = 15ms / latency 4 / supervision timeout 1.0 秒 を押し付ける。\n        // timeout 1 秒は取りこぼし 13 回で切断 (rs=0x08) になるため、\n        // Apple 準拠の値で出し直せるか試す。1 回目は 15ms、2 回目以降は\n        // 11.25ms (Apple が HID 向けに許す下限)。30 秒間隔で最大 3 回。\n        // 受理されたかは BT PARAM (更新完了ログ) の st= で判定する\n        if (connected_now && ble_conn_latency > 0 && param_req_count < 3 &&\n            (now_us - last_param_req_us) >= 30000000ULL) {\n            last_param_req_us = now_us;\n            param_req_count++;\n            uint16_t req_ci = (param_req_count == 1) ? 12 : 9;\n            printf("[BT] Re-requesting connection params n=%u ci=%u (now lat=%u st=%u)\\r\\n",\n                   (unsigned) param_req_count, (unsigned) req_ci,\n                   (unsigned) ble_conn_latency, (unsigned) ble_conn_timeout);\n            remote_log_eventf("BT PARAM-REQ n=%u ci=%u lat=0 to=4000 (now lat=%u st=%u)",\n                              (unsigned) param_req_count, (unsigned) req_ci,\n                              (unsigned) ble_conn_latency, (unsigned) ble_conn_timeout);\n            gap_request_connection_parameter_update(con_handle, req_ci, req_ci, 0, 400);\n        }\n    }'),
])

# --- 2026-10-31 深夜: 0x57 ストーム検知 / 早期再投入 / 再投入後の広告検証 / USB 可視化 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile int adv_enable_req = 0;\nstatic volatile bool adv_enabled_ok = false;\nstatic uint64_t adv_retry_next_us = 0;',
     'static volatile int adv_enable_req = 0;\nstatic volatile bool adv_enabled_ok = false;\nstatic uint64_t adv_retry_next_us = 0;\n// 【2026-10-31 00:44 実測】BT コア再投入で STACK は WORKING (st=2) まで戻るのに、\n// 広告有効化 (LE_SET_ADVERTISE_ENABLE) の完了通知が返らず広告が出ないまま\n// 「復旧した」と判断して休眠に入った。再投入後は広告が本当に出たか確認する\nstatic bool post_reload = false;\nstatic uint64_t adv_verify_deadline_us = 0;\nstatic uint8_t adv_verify_count = 0;'),
    ('                remote_log_eventf("BT FLOWCTL-RESET ctrl power-on reload=%d", reload ? 1 : 0);\n                hci_power_control(HCI_POWER_ON);',
     '                remote_log_eventf("BT FLOWCTL-RESET ctrl power-on reload=%d", reload ? 1 : 0);\n                post_reload = reload;\n                adv_verify_deadline_us = 0;\n                hci_power_control(HCI_POWER_ON);'),
    ('                } else {\n                    apply_slot_identity(current_slot);\n                }\n            }\n            break;\n        }',
     '                } else {\n                    apply_slot_identity(current_slot);\n                }\n                if (post_reload) {\n                    post_reload = false;\n                    adv_verify_count = 0;\n                    adv_verify_deadline_us = time_us_64() + 1500000ULL;\n                    remote_log_eventf("BT ADV-VERIFY armed");\n                }\n            }\n            break;\n        }'),
    ('        static uint8_t param_req_count = 0;\n        static uint64_t last_param_req_us = 0;',
     '        static uint8_t param_req_count = 0;\n        static uint64_t last_param_req_us = 0;\n        // 接続した瞬間の Completed Packets。ここから動かなければクレジットが\n        // 返っていない = 壊れた再接続 (2026-10-31 00:42 実測)\n        static uint32_t cp_at_connect = 0;'),
    ('            param_req_count = 0;\n            last_param_req_us = now_us;\n        }\n        was_connected = connected_now;',
     '            param_req_count = 0;\n            last_param_req_us = now_us;\n            cp_at_connect = health_cp_packets;\n        }\n        was_connected = connected_now;\n\n        // 【2026-10-31 00:42 実測】接続直後に 0x57 が連続し cp が凍結する\n        // 「壊れた再接続」では CAN_SEND_NOW は届き続けるため、タイマー側の\n        // credit_stall 判定が発動しなかった (1261 回の 0x57 を撒いた)。\n        // 0x57 の連続数 (aclrun) で直接検出して送信を 1 秒 1 回に絞る\n        if (connected_now && !credit_stall && health_acl_run >= 50) {\n            credit_stall = true;\n            credit_stall_next_probe_us = now_us + 1000000ULL;\n            remote_log_eventf("BT CREDIT-STALL start (storm aclrun=%u acl=%u cpd=%u)",\n                              (unsigned) health_acl_run,\n                              (unsigned) (health_acl_full - acl_at_last_ok),\n                              (unsigned) (health_cp_packets - cp_at_connect));\n        }'),
    ('        } else if (connected_now && !ctrl_reset_pending && now_us >= cooldown_until_us &&\n                   (health_acl_full - acl_at_last_ok) >= 40 &&\n                   (now_us - last_ok_us) > 120000000ULL &&\n                   (now_us - connected_since_us) > 15000000ULL) {',
     '        } else if (connected_now && !ctrl_reset_pending && now_us >= cooldown_until_us &&\n                   (now_us - connected_since_us) > 15000000ULL &&\n                   (((health_acl_full - acl_at_last_ok) >= 40 &&\n                     (now_us - last_ok_us) > 120000000ULL) ||\n                    // 絞っても (1 秒 1 回のプローブでも) クレジットが返らないまま\n                    // 20 秒 = 壊れた再接続。0x57 を撒き続ける前にコントローラを\n                    // 入れ直す (2026-10-31 00:42 は 120 秒待つ間に 1261 回撒いて\n                    // コントローラが広告コマンドを受け付けなくなった)\n                    (credit_stall && health_cp_packets == cp_at_connect &&\n                     (now_us - connected_since_us) > 20000000ULL))) {'),
    ('            remote_log_eventf("BT FLOWCTL-WEDGE ok_stall=%us acl=%u -> power-cycle+reload",\n                              (unsigned) ((now_us - last_ok_us) / 1000000ULL),\n                              (unsigned) (health_acl_full - acl_at_last_ok));',
     '            if (health_cp_packets == cp_at_connect) {\n                remote_log_eventf("BT NORESTORE cp frozen 20s acl=%u -> reload",\n                                  (unsigned) (health_acl_full - acl_at_last_ok));\n            } else {\n                remote_log_eventf("BT FLOWCTL-WEDGE ok_stall=%us acl=%u -> power-cycle+reload",\n                                  (unsigned) ((now_us - last_ok_us) / 1000000ULL),\n                                  (unsigned) (health_acl_full - acl_at_last_ok));\n            }'),
    ('    // 遅延させた広告有効化 (disable と同時だと打ち消されるため 200ms 後)\n    if (adv_enable_pending && now_us >= adv_enable_at_us) {\n        adv_enable_pending = false;\n        adv_set(1);\n    }',
     '    // 遅延させた広告有効化 (disable と同時だと打ち消されるため 200ms 後)\n    if (adv_enable_pending && now_us >= adv_enable_at_us) {\n        adv_enable_pending = false;\n        adv_set(1);\n    }\n\n    // コントローラ再投入後に「広告が本当に出たか」を確認する。\n    // ADV-EN の完了通知が返らないまま WORKING 到達 = 復旧と判断して休眠に入り、\n    // 実際には何も飛んでいない事故があった (2026-10-31 00:44)。1.5 秒待って\n    // ADV-EN が無ければ張り直し、3 回失敗したら諦めて電源再投入を促す\n    if (adv_verify_deadline_us != 0 && now_us >= adv_verify_deadline_us) {\n        if (adv_enabled_ok) {\n            adv_verify_deadline_us = 0;\n            remote_log_eventf("BT ADV-VERIFY ok n=%u", (unsigned) adv_verify_count);\n        } else if (adv_verify_count < 3) {\n            adv_verify_count++;\n            adv_verify_deadline_us = now_us + 1500000ULL;\n            gap_advertisements_enable(0);\n            adv_set(1);\n            remote_log_eventf("BT ADV-RETRY n=%u", (unsigned) adv_verify_count);\n        } else {\n            adv_verify_deadline_us = 0;\n            remote_log_eventf("BT CTRL-DEAD adv never enabled -> power cycle needed");\n            oled_set_status("Power Cycle!");\n            oled_show_toast("POWER CYCLE", 6000);\n        }\n    }'),
])

patch(WT + '/firmware/src/oled.cc', [
    ('    bool is_bt_mode = (ui_bt_state == OLED_BT_CONNECTED) ? true : ui_ble_mode;',
     '    // BLE が繋がっていても、送信が膠着して USB フォールバックに切り替わっている\n    // 間は「BLE で出ている」ように見せない (2026-10-31: 実際は USB 経路なのに\n    // BLE-FAST と表示され、フォールバックが死んでいることも分からなかった)\n    bool is_bt_mode = (ui_bt_state == OLED_BT_CONNECTED && !ble_hid_is_tx_stalled())\n                          ? true\n                          : ui_ble_mode;'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('        const bool usb_mounted = usb_is_mounted();',
     '        const bool usb_mounted = usb_is_mounted();\n        // USB デバイス側 (PC から見たリマッパー) の状態変化を残す。\n        // 2026-10-31: フラッシュ直後に macOS が configure に失敗し、12 時間\n        // u=0/0 のまま「USB モードなのに無反応」になった。ここで気づけるようにする\n        {\n            static bool prev_usb_mounted = false;\n            if (usb_mounted != prev_usb_mounted) {\n                prev_usb_mounted = usb_mounted;\n                remote_log_eventf("USB DEV %s", usb_mounted ? "configured" : "unconfigured");\n            }\n        }'),
])

# --- 2026-11-01: aclrun カウントの欠落修正 + 復帰直後の PARAM-REQ 抑制 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('    } else if (status == 0x57) { // BTSTACK_ACL_BUFFERS_FULL: 受理されず再要求になる\n        health_acl_full++;\n    }',
     '    } else if (status == 0x57) { // BTSTACK_ACL_BUFFERS_FULL: 受理されず再要求になる\n        health_acl_full++;\n        // 2026-11-01 修正: この 1 行が wake37 のミラーで欠けており、aclrun が\n        // 常に 0 のまま = 0x57 ストーム検知が一度も動かなかった\n        if (health_acl_run < 0xFFFF) health_acl_run++;\n    }'),
    ('static volatile uint16_t health_acl_run = 0;',
     'static volatile uint16_t health_acl_run = 0;\n// 最後に「長時間の無送信から復帰した」時刻。復帰直後はホスト側が不安定なので\n// 接続パラメータの再要求を 60 秒控える (2026-11-01 13:20 の連続切断への配慮)\nstatic volatile uint64_t last_resume_us = 0;'),
    ('            remote_log_eventf("BT RESUME gap=%us", (unsigned) ((now_us - last_send_us) / 1000000ULL));',
     '            remote_log_eventf("BT RESUME gap=%us", (unsigned) ((now_us - last_send_us) / 1000000ULL));\n            last_resume_us = now_us;'),
    ('        if (connected_now && ble_conn_latency > 0 && param_req_count < 3 &&\n            (now_us - last_param_req_us) >= 30000000ULL) {',
     '        // 復帰直後 (60 秒) は撃たない。スリープ明けはリンクが不安定で、\n        // パラメータ更新要求の直後に rs=0x08 が続いた実測がある (2026-11-01 13:20)\n        if (connected_now && ble_conn_latency > 0 && param_req_count < 3 &&\n            (now_us - last_param_req_us) >= 30000000ULL &&\n            (last_resume_us == 0 || (now_us - last_resume_us) >= 60000000ULL)) {'),
])

# --- 2026-11-03: lat 高止まり検知による自発再接続 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint32_t health_lat_max_ms = 0;',
     'static volatile uint32_t health_lat_max_ms = 0;\n// 【2026-11-03】膠着の前兆検知用。remote_log は health_lat_max_ms を HB ごとに\n// リセットするため、こちらで 10 秒窓の最大値を別に持つ\nstatic volatile uint32_t health_lat_win_max_ms = 0;'),
    ('                        if (d > health_lat_max_ms) health_lat_max_ms = d;',
     '                        if (d > health_lat_max_ms) health_lat_max_ms = d;\n                        if (d > health_lat_win_max_ms) health_lat_win_max_ms = d;'),
    ('static volatile uint64_t last_resume_us = 0;',
     'static volatile uint64_t last_resume_us = 0;\n// 【2026-11-03】送信スロット待ちが高い状態は膠着の前兆 (15:26 の膠着では\n// 6 分前から 36〜50ms が続いていた)。30ms 以上が 60 秒続いたら、チップが\n// 固まる前に自分から切断して張り直す。0 にすると無効化できる\n#ifndef BLE_LAT_HIGH_MS\n#define BLE_LAT_HIGH_MS 30\n#endif\n#ifndef BLE_LAT_HIGH_WINDOWS\n#define BLE_LAT_HIGH_WINDOWS 6   // 10 秒窓 × 6 = 60 秒\n#endif\n#ifndef BLE_LAT_WATCH_ENABLE\n#define BLE_LAT_WATCH_ENABLE 1\n#endif'),
    ('        // 【2026-10-31】接続パラメータの再要求。ホスト (macOS) は既定の',
     '        // 【2026-11-03】lat 高止まりでの自発再接続。\n        // CAN_SEND_NOW 待ち (lat) が 30ms 以上で 60 秒続くのは、コントローラが\n        // 送信スロットを回せなくなってきた合図 (15:26 の膠着では 6 分前から\n        // 36〜50ms が続いていた)。固まりきる前に一度きれいに切断して張り直す\n#if BLE_LAT_WATCH_ENABLE\n        {\n            static uint64_t lat_win_us = 0;\n            static uint8_t lat_high_windows = 0;\n            if (connected_now && !ctrl_reset_pending &&\n                (now_us - connected_since_us) > 30000000ULL) {\n                if (lat_win_us == 0) lat_win_us = now_us;\n                if ((now_us - lat_win_us) >= 10000000ULL) {\n                    uint32_t win_max = health_lat_win_max_ms;\n                    health_lat_win_max_ms = 0;\n                    lat_win_us = now_us;\n                    if (win_max >= BLE_LAT_HIGH_MS) {\n                        if (lat_high_windows < 0xFF) lat_high_windows++;\n                    } else {\n                        lat_high_windows = 0;\n                    }\n                    if (lat_high_windows >= BLE_LAT_HIGH_WINDOWS) {\n                        lat_high_windows = 0;\n                        remote_log_eventf("BT LAT-HIGH %ums x%u -> proactive reconnect",\n                                          (unsigned) win_max,\n                                          (unsigned) BLE_LAT_HIGH_WINDOWS);\n                        gap_disconnect(con_handle);\n                        return;\n                    }\n                }\n            } else {\n                lat_win_us = 0;\n                lat_high_windows = 0;\n            }\n        }\n#endif\n\n        // 【2026-10-31】接続パラメータの再要求。ホスト (macOS) は既定の'),
])

# --- 2026-11-04: ボンド消去後に予約済みの広告有効化を取り消す ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('                } else if (current_state != BLE_STATE_STANDBY_SILENT) {\n                    schedule_slot_transition(current_slot, is_pairing_mode);\n                } else {\n                    adv_set(0);\n                }',
     '                } else if (current_state != BLE_STATE_STANDBY_SILENT) {\n                    schedule_slot_transition(current_slot, is_pairing_mode);\n                } else {\n                    // 【2026-11-04】未ボンド (ボンド消去直後など) は広告を出さない。\n                    // 以前は切断直後に予約した「200ms 後の広告有効化」がそのまま\n                    // 発火し、ボンドを消した直後に旧ホストが再接続して暗号化まで\n                    // 通っていた (「Slot Cleared なのにすぐ slot4 で繋がる」)。\n                    // 予約を取り消して静音を維持する\n                    adv_enable_pending = false;\n                    adv_set(0);\n                }'),
])


# --- 2026-11-05: cp 停滞を膠着判定に使う / 再接続時に aclrun を戻す ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('        static uint32_t cp_at_connect = 0;',
     '        static uint32_t cp_at_connect = 0;\n        // 【2026-11-05】Completed Packets が最後に動いた時刻。0x57 のストームを\n        // 絞ると acl (0x57 回数) が伸びなくなり、acl 依存の膠着判定が飢えて\n        // 11 分間復旧しなかった。cp の停滞そのものを判定に使う\n        static uint32_t cp_last = 0;\n        static uint64_t cp_last_change_us = 0;'),
    ('            cp_at_connect = health_cp_packets;\n        }\n        was_connected = connected_now;',
     '            cp_at_connect = health_cp_packets;\n            cp_last = health_cp_packets;\n            cp_last_change_us = now_us;\n            // 再接続直後に前の接続の連続 0x57 を引きずらない\n            // (2026-11-05: 再接続 20ms 後に stale な aclrun=51 で誤って絞った)\n            health_acl_run = 0;\n        }\n        was_connected = connected_now;\n\n        if (health_cp_packets != cp_last) {\n            cp_last = health_cp_packets;\n            cp_last_change_us = now_us;\n        }'),
    ('                    (credit_stall && health_cp_packets == cp_at_connect &&\n                     (now_us - connected_since_us) > 20000000ULL))) {',
     '                    (credit_stall && (now_us - cp_last_change_us) > 20000000ULL))) {'),
    ('            if (health_cp_packets == cp_at_connect) {\n                remote_log_eventf("BT NORESTORE cp frozen 20s acl=%u -> reload",\n                                  (unsigned) (health_acl_full - acl_at_last_ok));',
     '            if ((now_us - cp_last_change_us) > 20000000ULL) {\n                remote_log_eventf("BT NORESTORE cp frozen %us acl=%u -> reload",\n                                  (unsigned) ((now_us - cp_last_change_us) / 1000000ULL),\n                                  (unsigned) (health_acl_full - acl_at_last_ok));'),
])


# --- 2026-11-06: CAN_SEND_NOW 2 秒不通で自発切断 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('        // 【2026-10-31 変更】以前は 2 回連続 (4 秒) で gap_disconnect していたが、',
     '        // 【2026-11-06】2 秒間 CAN_SEND_NOW が来ない = リンクが詰まり始めた最初の合図。\n        // 09:19 も 01:38 も 12:31 も、この「2 秒待ち」が最初の症状で、そこから\n        // 数十秒でクレジットが凍結し、チップが固まって再投入でも戻らなくなった。\n        // 固まる前に自分から切断 → 再広告すれば、0.5 秒程度で張り直せる見込み。\n        // 誤発動の連鎖を防ぐため 30 秒に 1 回まで\n#ifndef BLE_CANSEND_PROACT_ENABLE\n#define BLE_CANSEND_PROACT_ENABLE 1\n#endif\n#if BLE_CANSEND_PROACT_ENABLE\n        if (consecutive_can_send_timeouts == 1) {\n            static uint64_t last_proact_us = 0;\n            uint64_t now_p = time_us_64();\n            if ((now_p - last_proact_us) >= 30000000ULL) {\n                last_proact_us = now_p;\n                remote_log_eventf("BT CANSEND-PROACT 2s no grant -> disconnect");\n                gap_disconnect(con_handle);\n                return;\n            }\n        }\n#endif\n\n        // 【2026-10-31 変更】以前は 2 回連続 (4 秒) で gap_disconnect していたが、'),
])


# --- 2026-11-07: 膠着の切り分け用の付加情報 (hci_idle/cp_idle/rlog_age/rssi) ---
patch(WT + '/firmware/src/remote_log.cc', [
    ('static volatile uint32_t rl_send_errors = 0;',
     'static volatile uint32_t rl_send_errors = 0;\n// 【2026-11-07】膠着時の切り分け用: 最後に UDP を送った時刻と最後の RSSI。\n// 「CANSEND が来ない瞬間に Wi-Fi 送信が重なっていたか」を見る\nstatic volatile uint64_t rl_last_tx_us = 0;\nstatic volatile int32_t rl_last_rssi = -127;'),
    ('        err_t err = rl_udp_send_seq(inflight_seq, rchunk, rlen);\n        if (err == ERR_OK) {\n            rl_datagrams++;\n            inflight_sent_us = time_us_64();',
     '        err_t err = rl_udp_send_seq(inflight_seq, rchunk, rlen);\n        if (err == ERR_OK) {\n            rl_datagrams++;\n            rl_last_tx_us = time_us_64();\n            inflight_sent_us = time_us_64();'),
    ('    err_t err = rl_udp_send_seq(seq, chunk, clen);\n    if (err == ERR_OK) {\n        rl_datagrams++;\n        rl_seq = seq;',
     '    err_t err = rl_udp_send_seq(seq, chunk, clen);\n    if (err == ERR_OK) {\n        rl_datagrams++;\n        rl_last_tx_us = time_us_64();\n        rl_seq = seq;'),
    ('        if (cyw43_wifi_get_rssi(&cyw43_state, &rssi_val) == 0) {\n            rssi = rssi_val;',
     '        if (cyw43_wifi_get_rssi(&cyw43_state, &rssi_val) == 0) {\n            rssi = rssi_val;\n            rl_last_rssi = rssi_val;'),
    ('void remote_log_count_forward(void) { count_forward++; }',
     'void remote_log_count_forward(void) { count_forward++; }\n\n// 【2026-11-07】膠着時の切り分け用 (CANSEND-TO の付加情報)\nuint32_t remote_log_tx_age_ms(void) {\n    if (rl_last_tx_us == 0) return 0xFFFFFFFFu;\n    return (uint32_t) ((time_us_64() - rl_last_tx_us) / 1000ULL);\n}\n\nint remote_log_last_rssi(void) { return (int) rl_last_rssi; }'),
])

patch(WT + '/firmware/src/remote_log.h', [
    ('void remote_log_count_loop(void);',
     'void remote_log_count_loop(void);\nuint32_t remote_log_tx_age_ms(void);\nint remote_log_last_rssi(void);'),
    ('static inline void remote_log_count_loop(void) {}',
     'static inline void remote_log_count_loop(void) {}\nstatic inline uint32_t remote_log_tx_age_ms(void) { return 0xFFFFFFFFu; }\nstatic inline int remote_log_last_rssi(void) { return -127; }'),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint32_t health_cp_events = 0;',
     'static volatile uint32_t health_cp_events = 0;\n// 【2026-11-07】膠着の切り分け用。最後に HCI イベントを受けた時刻と、最後に\n// Completed Packets を受けた時刻。CANSEND が来ない瞬間のこの 2 つで\n// 「チップが止まった (hci_idle 大)」か「電波/相手が応答しない (cp_idle だけ大)」を分ける\nstatic volatile uint64_t health_last_hci_us = 0;\nstatic volatile uint64_t health_last_cp_us = 0;'),
    ('            health_cp_events++;\n            health_cp_packets += total;',
     '            health_cp_events++;\n            health_cp_packets += total;\n            health_last_cp_us = time_us_64();'),
    ('static void packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {',
     'static void packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {\n    // 【2026-11-07】HCI イベントが来ているか (チップ/ドライバ生存確認)\n    if (packet_type == HCI_EVENT_PACKET) health_last_hci_us = time_us_64();'),
    ('        remote_log_eventf("CANSEND-TO n=%d", consecutive_can_send_timeouts);',
     '        {\n            // 膠着の切り分け: チップは生きているか / Wi-Fi 送信と重なったか\n            uint64_t now_d = time_us_64();\n            uint32_t hci_idle = (health_last_hci_us != 0)\n                                    ? (uint32_t) ((now_d - health_last_hci_us) / 1000ULL)\n                                    : 0xFFFFFFFFu;\n            uint32_t cp_idle = (health_last_cp_us != 0)\n                                   ? (uint32_t) ((now_d - health_last_cp_us) / 1000ULL)\n                                   : 0xFFFFFFFFu;\n            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi());\n        }'),
])


# --- 2026-11-07: 接続直後 2 秒で接続パラメータを再要求 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('            param_req_count = 0;\n            last_param_req_us = now_us;\n            cp_at_connect = health_cp_packets;',
     '            param_req_count = 0;\n            // 【2026-11-07】接続直後はホスト既定 (st=1 秒) に戻っているので、\n            // 30 秒待たず **2 秒後** に 1 回目の再要求を出す。30 秒待つ間に\n            // 1 秒の監視窓で切れて再接続…を繰り返す「弱い状態のループ」に\n            // 入っていた (21:57 実測: 再接続 → 0.5〜2 秒で rs=0x08)\n            if (now_us > 28000000ULL) {\n                last_param_req_us = now_us - 28000000ULL;\n            } else {\n                last_param_req_us = 0;\n            }\n            cp_at_connect = health_cp_packets;'),
])


# --- 2026-11-09: CANSEND-TO で即 USB フォールバック ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi());\n        }',
     '            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi());\n        }\n        // 【2026-11-09】送信要求が 2 秒通らない = アプリ状態が CONNECTED でも\n        // リンクは実質死んでいる。ここで tx_stalled を立てないと、転送先が\n        // BLE のまま固定されて USB フォールバックが動かず、OLED も\n        // 「繋がっている」表示のままになる (2026-11-09 23:02 実測)。\n        // 送信が 1 回でも成功すれば health_ok が進み、自動で解除される\n        health_tx_stalled = true;'),
])


# --- 2026-11-11: USB 未 configure の再アタッチを諦めない ---
patch(WT + '/firmware/src/main.cc', [
    ('            static uint64_t usb_retry_next_us = 0;\n            static uint64_t usb_reconnect_at_us = 0;\n            static int usb_retry_count = 0;\n            uint64_t now_usb = time_us_64();\n            if (tud_mounted()) {\n                usb_retry_count = 0;\n            } else if (usb_reconnect_at_us == 0 && usb_retry_count < 5 &&\n                       now_usb >= usb_retry_next_us) {\n                usb_retry_next_us = now_usb + 3000000ULL;\n                usb_retry_count++;\n                tud_disconnect();\n                usb_reconnect_at_us = now_usb + 100000ULL;\n                printf("[USB] not mounted -> re-attach (%d/5)\\r\\n", usb_retry_count);\n            }',
     '            static uint64_t usb_retry_next_us = 0;\n            static uint64_t usb_reconnect_at_us = 0;\n            static int usb_retry_count = 0;\n            uint64_t now_usb = time_us_64();\n            // 【2026-11-11】起動直後はホストがまだ列挙中のことがあるので、\n            // 最初の再アタッチは 5 秒待つ\n            if (usb_retry_next_us == 0) {\n                usb_retry_next_us = now_usb + 5000000ULL;\n            }\n            if (tud_mounted()) {\n                usb_retry_count = 0;\n            } else if (usb_reconnect_at_us == 0 && now_usb >= usb_retry_next_us) {\n                // 速い再試行 5 回 → それでも駄目なら 60 秒間隔で**諦めずに**続ける。\n                // 以前は 5 回で打ち切っていたため、フラッシュ直後に macOS が\n                // configure に失敗すると挿し直すまで永久に USB が死んだままだった\n                // (2026-11-09 23:07〜11-11 21:46 の 2 日間、u=0/0 のまま)\n                if (usb_retry_count < 5) {\n                    usb_retry_next_us = now_usb + 3000000ULL;\n                } else {\n                    usb_retry_next_us = now_usb + 60000000ULL;\n                }\n                usb_retry_count++;\n                tud_disconnect();\n                usb_reconnect_at_us = now_usb + 100000ULL;\n                printf("[USB] not mounted -> re-attach (%d)\\r\\n", usb_retry_count);\n                remote_log_eventf("USB DEV re-attach n=%d", usb_retry_count);\n            }'),
])


# --- 2026-11-12: 寿命仮説の切り分け (conn/heap/temp) ---
patch(WT + '/firmware/src/remote_log.cc', [
    ('int remote_log_last_rssi(void) { return (int) rl_last_rssi; }',
     'int remote_log_last_rssi(void) { return (int) rl_last_rssi; }\n\n// 【2026-11-12】寿命仮説の切り分け用。ヒープ使用量 (newlib の malloc 統計)\n#include <malloc.h>\nuint32_t remote_log_heap_used(void) {\n    struct mallinfo mi = mallinfo();\n    return (uint32_t) mi.uordblks;\n}\n\n// 【2026-11-12】RP2040 内蔵温度センサ (ADC4)。熱で無線部が劣化する仮説の判定用。\n// 15 秒に 1 回しか呼ばないので、初回だけ ADC を初期化する\n#include "hardware/adc.h"\nint remote_log_chip_temp_c(void) {\n    static bool adc_ready = false;\n    if (!adc_ready) {\n        adc_init();\n        adc_set_temp_sensor_enabled(true);\n        adc_ready = true;\n    }\n    adc_select_input(4);\n    uint16_t raw = adc_read();\n    float v = (float) raw * 3.3f / 4096.0f;\n    float t = 27.0f - (v - 0.706f) / 0.001721f;\n    return (int) (t + (t >= 0.0f ? 0.5f : -0.5f));\n}'),
    ('sus=%u clat=%u st=%u cu=%u aclrun=%u cpd=%u",',
     'sus=%u clat=%u st=%u cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d",'),
    ('                              (unsigned) h.acl_run, (unsigned) cp_packets_delta);',
     '                              (unsigned) h.acl_run, (unsigned) cp_packets_delta,\n                              // 【2026-11-12】寿命仮説の切り分け\n                              (unsigned) h.conn_count, (unsigned) remote_log_heap_used(),\n                              remote_log_chip_temp_c());'),
])

patch(WT + '/firmware/src/remote_log.h', [
    ('int remote_log_last_rssi(void);',
     'int remote_log_last_rssi(void);\nuint32_t remote_log_heap_used(void);\nint remote_log_chip_temp_c(void);'),
    ('static inline int remote_log_last_rssi(void) { return -127; }',
     'static inline int remote_log_last_rssi(void) { return -127; }\nstatic inline uint32_t remote_log_heap_used(void) { return 0; }\nstatic inline int remote_log_chip_temp_c(void) { return 0; }'),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ('    uint32_t acl_run;    // 連続 0x57 の回数 (成功で 0 に戻る)',
     '    uint32_t acl_run;    // 連続 0x57 の回数 (成功で 0 に戻る)\n    // 【2026-11-12】起動後の接続成立回数。「N 回で死ぬ」仮説の判定用\n    uint32_t conn_count;'),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint64_t health_last_cp_us = 0;',
     'static volatile uint64_t health_last_cp_us = 0;\n// 【2026-11-12】起動後の接続成立回数 (寿命仮説①の判定用)\nstatic volatile uint32_t health_conn_count = 0;'),
    ('    out->acl_run = health_acl_run;',
     '    out->acl_run = health_acl_run;\n    out->conn_count = health_conn_count;'),
    ('            health_acl_run = 0;\n        }\n        was_connected = connected_now;',
     '            health_acl_run = 0;\n            health_conn_count++;\n        }\n        was_connected = connected_now;'),
    ('            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi());',
     '            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi(), (unsigned) health_conn_count,\n                              (unsigned) remote_log_heap_used(), remote_log_chip_temp_c());'),
])

patch(WT + '/firmware/CMakeLists.txt', [
    ('    target_link_libraries(remapper\n        pico_btstack_ble\n        pico_btstack_cyw43\n        hardware_flash\n        pico_btstack_flash_bank\n        pico_multicore\n    )',
     '    target_link_libraries(remapper\n        pico_btstack_ble\n        pico_btstack_cyw43\n        hardware_flash\n        pico_btstack_flash_bank\n        pico_multicore\n        # 【2026-11-12】RP2040 内蔵温度センサの読み出し (寿命仮説の切り分け)\n        hardware_adc\n    )'),
])


# --- 2026-11-12: BL-43 フロー制御設定の A/B (BL43_NO_FLOW_CONTROL) ---
patch(WT + '/firmware/src/btstack_config.h', [
    ('#define MAX_NR_CONTROLLER_ACL_BUFFERS 3\n#define MAX_NR_CONTROLLER_SCO_PACKETS 3\n#define ENABLE_HCI_CONTROLLER_TO_HOST_FLOW_CONTROL\n#define HCI_HOST_ACL_PACKET_LEN 1024\n#define HCI_HOST_ACL_PACKET_NUM 3\n#define HCI_HOST_SCO_PACKET_LEN 120\n#define HCI_HOST_SCO_PACKET_NUM 3',
     '// 【2026-11-12】BL-43 フロー制御設定の A/B 用に切り替え可能にした。\n// -DBL43_NO_FLOW_CONTROL=ON で BTstack 既定向き (EhHHKB2 と同じ構成) になる\n#if !defined(BL43_NO_FLOW_CONTROL)\n#define MAX_NR_CONTROLLER_ACL_BUFFERS 3\n#define MAX_NR_CONTROLLER_SCO_PACKETS 3\n#define ENABLE_HCI_CONTROLLER_TO_HOST_FLOW_CONTROL\n#define HCI_HOST_ACL_PACKET_LEN 1024\n#define HCI_HOST_ACL_PACKET_NUM 3\n#define HCI_HOST_SCO_PACKET_LEN 120\n#define HCI_HOST_SCO_PACKET_NUM 3\n#endif'),
])

patch(WT + '/firmware/CMakeLists.txt', [
    ('    if(BLE_LOCK_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LOCK_DISABLE=1)\n    endif()',
     '    if(BLE_LOCK_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LOCK_DISABLE=1)\n    endif()\n\n    # 【2026-11-12】BL-43 フロー制御設定の A/B 用。\n    # btstack_config.h は BTstack 側のソース (hci.c 等) も読むため、\n    # ライブラリ側にも定義を渡さないと効かない\n    option(BL43_NO_FLOW_CONTROL "Disable the BL-43 flow control config (A/B test)" OFF)\n    if(BL43_NO_FLOW_CONTROL)\n        target_compile_definitions(remapper PUBLIC BL43_NO_FLOW_CONTROL=1)\n        if(TARGET pico_btstack_ble)\n            target_compile_definitions(pico_btstack_ble INTERFACE BL43_NO_FLOW_CONTROL=1)\n        endif()\n        if(TARGET pico_btstack_cyw43)\n            target_compile_definitions(pico_btstack_cyw43 INTERFACE BL43_NO_FLOW_CONTROL=1)\n        endif()\n    endif()'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(BLE_LOCK_DISABLE) && BLE_LOCK_DISABLE\n    // 切り分け用ビルドの取り違え防止 (常用ビルドでは出ない)\n    remote_log_eventf("BUILD VARIANT ble_lock=disabled");\n#endif',
     '#if defined(BLE_LOCK_DISABLE) && BLE_LOCK_DISABLE\n    // 切り分け用ビルドの取り違え防止 (常用ビルドでは出ない)\n    remote_log_eventf("BUILD VARIANT ble_lock=disabled");\n#endif\n#if defined(BL43_NO_FLOW_CONTROL) && BL43_NO_FLOW_CONTROL\n    // 【2026-11-12】BL-43 フロー制御設定の A/B 用 (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT bl43_flowctl=off");\n#endif'),
])


# --- 2026-11-12: 広告が出ない膠着の検出と自動再起動 (wake55) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile bool adv_enable_pending = false;  // 遅延させる広告有効化\nstatic uint64_t adv_enable_at_us = 0;',
     'static volatile bool adv_enable_pending = false;  // 遅延させる広告有効化\nstatic uint64_t adv_enable_at_us = 0;\n\n// 【2026-11-12】広告が出たかどうかの監視。\n// チップが固まると LE Set Advertise Enable の完了通知が返らなくなり、\n// 広告が出ないまま「切断中」で居座る。ADV-EN が返らない = コントローラが\n// HCI を受け付けていない = 復旧不能と判断して自動再起動する\n#ifndef BLE_DEAD_DETECT_ENABLE\n#define BLE_DEAD_DETECT_ENABLE 1\n#endif\n#ifndef BLE_DEAD_ADV_TIMEOUT_MS\n#define BLE_DEAD_ADV_TIMEOUT_MS 3000\n#endif\n#ifndef BLE_DEAD_ADV_RETRIES\n#define BLE_DEAD_ADV_RETRIES 3\n#endif\n#ifndef BLE_AUTO_REBOOT_MIN_UPTIME_S\n#define BLE_AUTO_REBOOT_MIN_UPTIME_S 3600\n#endif\nstatic volatile uint64_t adv_pending_since_us = 0;\nstatic uint8_t adv_fail_count = 0;\nstatic bool ble_dead_declared = false;\nstatic bool ble_dead_snapshot_done = false;\nstatic uint64_t ble_dead_since_us = 0;\nstatic uint64_t ble_reboot_at_us = 0;\nstatic uint64_t ble_dead_wait_log_us = 0;'),
    ('static void adv_set(int enable) {\n    adv_enable_req = enable;\n    gap_advertisements_enable(enable);\n}',
     'static void adv_set(int enable) {\n    adv_enable_req = enable;\n    // 【2026-11-12】enable 要求から ADV-EN 完了までの経過を測る\n    if (enable) {\n        adv_pending_since_us = time_us_64();\n    } else {\n        adv_pending_since_us = 0;\n    }\n    gap_advertisements_enable(enable);\n}'),
    ('                adv_enabled_ok = (st == 0) && (adv_enable_req != 0);\n                remote_log_eventf("ADV-EN status=0x%02X en=%d slot=%d pair=%d st=%d",',
     '                adv_enabled_ok = (st == 0) && (adv_enable_req != 0);\n                if (st == 0) {\n                    // 広告が出た → 監視を解除（チップは生きている）\n                    adv_pending_since_us = 0;\n                    adv_fail_count = 0;\n                    ble_dead_declared = false;\n                    ble_dead_snapshot_done = false;\n                    ble_reboot_at_us = 0;\n                }\n                remote_log_eventf("ADV-EN status=0x%02X en=%d slot=%d pair=%d st=%d",'),
    ('#include "pico/unique_id.h"',
     '#include "pico/unique_id.h"\n#include "hardware/watchdog.h"'),
    ('    // コントローラ再投入後に「広告が本当に出たか」を確認する。',
     '#if BLE_DEAD_DETECT_ENABLE\n    // 【2026-11-12】広告が出ないまま居座る状態（＝チップが HCI を受け付けない）を検出し、\n    // 状況を記録したうえで、条件を満たせば自動で再起動する。\n    // ループ防止は「起動後 BLE_AUTO_REBOOT_MIN_UPTIME_S 秒は再起動しない」だけで行う\n    {\n        uint64_t now_d = time_us_64();\n        if (!ble_dead_declared && adv_pending_since_us != 0 &&\n            (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {\n            if (adv_fail_count < BLE_DEAD_ADV_RETRIES) {\n                adv_fail_count++;\n                adv_pending_since_us = now_d;\n                gap_advertisements_enable(0);\n                adv_set(1);\n                remote_log_eventf("BT ADV-NOACK retry=%u", (unsigned) adv_fail_count);\n            } else {\n                ble_dead_declared = true;\n                ble_dead_since_us = now_d;\n                adv_pending_since_us = 0;\n            }\n        }\n\n        if (ble_dead_declared) {\n            if (!ble_dead_snapshot_done) {\n                ble_dead_snapshot_done = true;\n                ble_dead_wait_log_us = now_d;\n                remote_log_eventf(\n                    "BT DEAD-SNAP up=%us conn=%u heap=%u temp=%d rssi=%d slot=%d bonded=%d "\n                    "ok=%u cp=%u disc=%u rs=0x%02X acl=%u blk=%u adv_ok=%d",\n                    (unsigned) (now_d / 1000000ULL), (unsigned) health_conn_count,\n                    (unsigned) remote_log_heap_used(), remote_log_chip_temp_c(),\n                    remote_log_last_rssi(), current_slot + 1,\n                    is_slot_bonded(current_slot) ? 1 : 0, (unsigned) health_ok,\n                    (unsigned) health_cp_packets, (unsigned) health_disc,\n                    (unsigned) health_disc_reason, (unsigned) health_acl_full,\n                    (unsigned) health_blocked, adv_enabled_ok ? 1 : 0);\n                health_tx_stalled = true; // 以後 USB で運用\n            }\n            if ((now_d / 1000000ULL) >= (uint64_t) BLE_AUTO_REBOOT_MIN_UPTIME_S) {\n                if (ble_reboot_at_us == 0) {\n                    ble_reboot_at_us = now_d + 500000ULL; // ログ送信の猶予\n                    remote_log_eventf("BT AUTO-REBOOT adv_stuck up=%us",\n                                      (unsigned) (now_d / 1000000ULL));\n                } else if (now_d >= ble_reboot_at_us) {\n                    printf("[BT] auto reboot (advertising stuck, uptime=%us)\\r\\n",\n                           (unsigned) (now_d / 1000000ULL));\n                    watchdog_reboot(0, 0, 100);\n                    while (true) tight_loop_contents();\n                }\n            } else if ((now_d - ble_dead_wait_log_us) >= 300000000ULL) {\n                ble_dead_wait_log_us = now_d;\n                remote_log_eventf("BT DEAD-WAIT up=%us (reboot at %us)",\n                                  (unsigned) (now_d / 1000000ULL),\n                                  (unsigned) BLE_AUTO_REBOOT_MIN_UPTIME_S);\n            }\n        }\n    }\n#endif\n\n    // コントローラ再投入後に「広告が本当に出たか」を確認する。'),
])


# --- 2026-11-12: LAT-HIGH 無効化オプション (wake54) ---
patch(WT + '/firmware/CMakeLists.txt', [
    ('option(BLE_LOCK_DISABLE "Disable ble_lock (BL-45 bisect only)" OFF)',
     'option(BLE_LOCK_DISABLE "Disable ble_lock (BL-45 bisect only)" OFF)\n# 【2026-11-12】lat 高止まりでの自発再接続 (wake43) を無効化する\noption(BLE_LAT_WATCH_DISABLE "Disable the LAT-HIGH proactive reconnect (wake54)" OFF)'),
    ('    if(BLE_LOCK_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LOCK_DISABLE=1)\n    endif()',
     '    if(BLE_LOCK_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LOCK_DISABLE=1)\n    endif()\n    if(BLE_LAT_WATCH_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LAT_WATCH_ENABLE=0)\n    endif()'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(BL43_NO_FLOW_CONTROL) && BL43_NO_FLOW_CONTROL\n    // 【2026-11-12】BL-43 フロー制御設定の A/B 用 (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT bl43_flowctl=off");\n#endif',
     '#if defined(BL43_NO_FLOW_CONTROL) && BL43_NO_FLOW_CONTROL\n    // 【2026-11-12】BL-43 フロー制御設定の A/B 用 (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT bl43_flowctl=off");\n#endif\n#if defined(BLE_LAT_WATCH_ENABLE) && !BLE_LAT_WATCH_ENABLE\n    // 【2026-11-12】LAT-HIGH 自発再接続を無効化したビルド (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT lat_watch=off");\n#endif'),
])


# --- 2026-11-12: DEAD 監視は未接続時のみ（誤検出防止） ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('        if (!ble_dead_declared && adv_pending_since_us != 0 &&\n            (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {',
     '        // 【2026-11-12】接続中は広告しないので、ADV-EN が返らないのは正常。\n        // 未接続のときだけ監視する（接続直後の Command Disallowed で誤検出しないため）\n        if (!ble_dead_declared && adv_pending_since_us != 0 &&\n            con_handle == HCI_CON_HANDLE_INVALID &&\n            (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {'),
    ('            health_acl_run = 0;\n            health_conn_count++;\n        }\n        was_connected = connected_now;',
     '            health_acl_run = 0;\n            health_conn_count++;\n            // 接続した = 広告は不要。ADV 監視も解除する\n            adv_pending_since_us = 0;\n            adv_fail_count = 0;\n            ble_dead_declared = false;\n            ble_dead_snapshot_done = false;\n            ble_reboot_at_us = 0;\n        }\n        was_connected = connected_now;'),
])


# --- 2026-11-13: 切断完了が来ない膠着も検出する ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('        // 【2026-11-12】接続中は広告しないので、ADV-EN が返らないのは正常。\n        // 未接続のときだけ監視する（接続直後の Command Disallowed で誤検出しないため）\n        if (!ble_dead_declared && adv_pending_since_us != 0 &&\n            con_handle == HCI_CON_HANDLE_INVALID &&\n            (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {',
     '        // 【2026-11-13】「切断要求を出した後は広告が立ち上がるはず」という期待で\n        // タイマを張る。切断完了イベント自体が来ない（＝チップが固まった）ケースも\n        // 捕まえたいので、未接続かどうかでは判定しない。\n        // 接続が成立すればその時点でクリアされるので、正常な競合では発動しない\n        if (!ble_dead_declared && adv_pending_since_us != 0 &&\n            (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {'),
    ('                remote_log_eventf("BT CANSEND-PROACT 2s no grant -> disconnect");',
     '                remote_log_eventf("BT CANSEND-PROACT 2s no grant -> disconnect");\n                // 【2026-11-13】切断要求を出した = 以降は広告が立ち上がるはず。\n                // 切断完了イベントが来ない場合はここから 3 秒で検出する\n                adv_pending_since_us = time_us_64();'),
])


# --- 2026-11-13: PROACT 後の無反応を直接検出する ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint64_t adv_pending_since_us = 0;',
     'static volatile uint64_t adv_pending_since_us = 0;\n// 【2026-11-13】PROACT で切断要求を出した時刻。切断完了も広告も来ない\n// (= コントローラが HCI を受け付けない) ケースを、他の要因に邪魔されず検出する\n#ifndef BLE_PROACT_DEAD_MS\n#define BLE_PROACT_DEAD_MS 15000\n#endif\nstatic volatile uint64_t proact_pending_us = 0;'),
    ('                adv_pending_since_us = time_us_64();\n                gap_disconnect(con_handle);\n                return;',
     '                adv_pending_since_us = time_us_64();\n                proact_pending_us = time_us_64();\n                gap_disconnect(con_handle);\n                return;'),
    ('            adv_pending_since_us = 0;\n            adv_fail_count = 0;\n            ble_dead_declared = false;\n            ble_dead_snapshot_done = false;\n            ble_reboot_at_us = 0;\n        }\n        was_connected = connected_now;',
     '            adv_pending_since_us = 0;\n            adv_fail_count = 0;\n            ble_dead_declared = false;\n            ble_dead_snapshot_done = false;\n            ble_reboot_at_us = 0;\n            proact_pending_us = 0;\n        }\n        was_connected = connected_now;'),
    ('        if (!ble_dead_declared && adv_pending_since_us != 0 &&\n            (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {',
     '        // 【2026-11-13】PROACT で切断要求を出して 15 秒、切断完了も広告も来ない\n        // = コントローラが HCI を受け付けていない。アプリの状態 (CONNECTED のまま)\n        // は信用できないので、この経路で判定する\n        if (!ble_dead_declared && proact_pending_us != 0 &&\n            (now_d - proact_pending_us) > (BLE_PROACT_DEAD_MS * 1000ULL)) {\n            ble_dead_declared = true;\n            ble_dead_since_us = now_d;\n            proact_pending_us = 0;\n            adv_pending_since_us = 0;\n        } else if (!ble_dead_declared && adv_pending_since_us != 0 &&\n                   (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {'),
    ('            health_tx_stalled = false;\n            credit_stall = false; // クレジットが戻った',
     '            health_tx_stalled = false;\n            credit_stall = false; // クレジットが戻った\n            proact_pending_us = 0; // 送信が戻った = チップは生きている'),
])


# --- 2026-11-13: HCI コマンドクレジット (ccmd) の観測 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('                remote_log_eventf("BT ADV-NOACK retry=%u", (unsigned) adv_fail_count);',
     '                // 【2026-11-13】ccmd=0 なら BTstack の HCI コマンドクレジットが\n                // 枯渇している (= Command Complete を取りこぼした) 証拠\n                remote_log_eventf("BT ADV-NOACK retry=%u ccmd=%d",\n                                  (unsigned) adv_fail_count,\n                                  hci_can_send_command_packet_now() ? 1 : 0);'),
    ('                    "BT DEAD-SNAP up=%us conn=%u heap=%u temp=%d rssi=%d slot=%d bonded=%d "\n                    "ok=%u cp=%u disc=%u rs=0x%02X acl=%u blk=%u adv_ok=%d",',
     '                    "BT DEAD-SNAP up=%us conn=%u heap=%u temp=%d rssi=%d slot=%d bonded=%d "\n                    "ok=%u cp=%u disc=%u rs=0x%02X acl=%u blk=%u adv_ok=%d ccmd=%d",'),
    ('                    (unsigned) health_blocked, adv_enabled_ok ? 1 : 0);',
     '                    (unsigned) health_blocked, adv_enabled_ok ? 1 : 0,\n                    // 【2026-11-13】HCI コマンドクレジットが残っているか\n                    hci_can_send_command_packet_now() ? 1 : 0);'),
    ('            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi(), (unsigned) health_conn_count,\n                              (unsigned) remote_log_heap_used(), remote_log_chip_temp_c());',
     '            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d ccmd=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi(), (unsigned) health_conn_count,\n                              (unsigned) remote_log_heap_used(), remote_log_chip_temp_c(),\n                              hci_can_send_command_packet_now() ? 1 : 0);'),
])


# --- 2026-11-13: DEAD 前に HCI 電源入れ直しでクレジット復活を試す (wake60) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint64_t proact_pending_us = 0;',
     'static volatile uint64_t proact_pending_us = 0;\n// 【2026-11-13】HCI コマンドクレジット枯渇 (ccmd=0) 対策。\n// hci_power_control(ON) は num_cmd_packets を 1 に戻すので、電源を入れ直せば\n// クレジットが復活する。再起動の前に 1 回だけ試す\nstatic bool hci_recycle_done = false;'),
    ('            ble_reboot_at_us = 0;\n            proact_pending_us = 0;\n        }\n        was_connected = connected_now;',
     '            ble_reboot_at_us = 0;\n            proact_pending_us = 0;\n            hci_recycle_done = false;\n        }\n        was_connected = connected_now;'),
    ('        if (!ble_dead_declared && proact_pending_us != 0 &&\n            (now_d - proact_pending_us) > (BLE_PROACT_DEAD_MS * 1000ULL)) {\n            ble_dead_declared = true;\n            ble_dead_since_us = now_d;\n            proact_pending_us = 0;\n            adv_pending_since_us = 0;\n        } else if (!ble_dead_declared && adv_pending_since_us != 0 &&\n                   (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {',
     '        if (!ble_dead_declared && !hci_recycle_done && !ctrl_reset_pending &&\n            ((proact_pending_us != 0 &&\n              (now_d - proact_pending_us) > (BLE_PROACT_DEAD_MS * 1000ULL)) ||\n             (adv_pending_since_us != 0 &&\n              (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)))) {\n            // 【2026-11-13】まず HCI 電源の入れ直しでクレジットを復活させる。\n            // ファーム再投入はしない (ctrl_reload_btcore = false)\n            hci_recycle_done = true;\n            adv_pending_since_us = 0;\n            proact_pending_us = now_d; // 15 秒の再判定タイマを張り直す\n            adv_fail_count = 0;\n            remote_log_eventf("BT HCI-RECYCLE ccmd=%d",\n                              hci_can_send_command_packet_now() ? 1 : 0);\n            ctrl_reset_pending = true;\n            ctrl_reload_btcore = false;\n            hci_power_control(HCI_POWER_OFF);\n            return;\n        }\n\n        if (!ble_dead_declared && proact_pending_us != 0 &&\n            (now_d - proact_pending_us) > (BLE_PROACT_DEAD_MS * 1000ULL)) {\n            ble_dead_declared = true;\n            ble_dead_since_us = now_d;\n            proact_pending_us = 0;\n            adv_pending_since_us = 0;\n        } else if (!ble_dead_declared && adv_pending_since_us != 0 &&\n                   (now_d - adv_pending_since_us) > (BLE_DEAD_ADV_TIMEOUT_MS * 1000ULL)) {'),
])


# --- 2026-11-13: Flash 書き込み計測 + ストレス書き込み + HB に ccmd ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static void save_slot_bonded_mask(uint8_t mask) {',
     '// 【2026-11-13】TLV (Flash) 書き込みの所要時間を記録する。\n// Flash 書き込み中は XIP が止まるため、CYW43 ドライバが動けず HCI イベントを\n// 取りこぼす仮説の検証用。1ms 以上かかったときだけ記録する\nstatic void tlv_store_timed(uint32_t tag, const void* data, int len, const char* kind) {\n    if (!tlv_impl) return;\n    uint64_t t0 = time_us_64();\n    tlv_impl->store_tag(&tlv_context, tag, (const uint8_t*) data, len);\n    uint32_t ms = (uint32_t) ((time_us_64() - t0) / 1000ULL);\n    if (ms >= 1) {\n        remote_log_eventf("BT FLASH-WRITE kind=%s ms=%u", kind, (unsigned) ms);\n    }\n}\n\n// 【2026-11-13】Flash 書き込みが HCI イベント取りこぼしの原因かの検証用。\n// FLASH_STRESS_MS > 0 で、その間隔でダミーの TLV 書き込みを繰り返す\n#ifndef FLASH_STRESS_MS\n#define FLASH_STRESS_MS 0\n#endif\n#if FLASH_STRESS_MS > 0\n#define TLV_TAG_STRESS 0x53545253u\n#endif\n\nstatic void save_slot_bonded_mask(uint8_t mask) {'),
    ('    tlv_impl->store_tag(&tlv_context, TLV_TAG_SLOT_BOND_MASK, &mask, sizeof(mask));',
     '    tlv_store_timed(TLV_TAG_SLOT_BOND_MASK, &mask, sizeof(mask), "mask");'),
    ('    tlv_impl->store_tag(&tlv_context, TLV_TAG_SLOT_PEERS, (uint8_t*)slot_peers, sizeof(slot_peers));',
     '    tlv_store_timed(TLV_TAG_SLOT_PEERS, slot_peers, sizeof(slot_peers), "peers");'),
    ('    tlv_impl->store_tag(&tlv_context, TLV_TAG_SLOT_SALTS, (uint8_t*)slot_salts, sizeof(slot_salts));',
     '    tlv_store_timed(TLV_TAG_SLOT_SALTS, slot_salts, sizeof(slot_salts), "salts");'),
    ('static void ble_hid_task_locked(void) {\n    static uint64_t last_countdown_check_us = 0;\n    uint64_t now_us = time_us_64();',
     'static void ble_hid_task_locked(void) {\n    static uint64_t last_countdown_check_us = 0;\n    uint64_t now_us = time_us_64();\n\n#if FLASH_STRESS_MS > 0\n    // 【2026-11-13】Flash 書き込みストレス (検証専用)\n    {\n        static uint64_t next_stress_us = 0;\n        static uint32_t stress_n = 0;\n        if (next_stress_us == 0) next_stress_us = now_us + (FLASH_STRESS_MS * 1000ULL);\n        if (now_us >= next_stress_us) {\n            next_stress_us = now_us + (FLASH_STRESS_MS * 1000ULL);\n            stress_n++;\n            if (tlv_impl) {\n                uint32_t v = stress_n;\n                uint64_t t0 = time_us_64();\n                tlv_impl->store_tag(&tlv_context, TLV_TAG_STRESS, (const uint8_t*) &v, sizeof(v));\n                remote_log_eventf("BT FLASH-STRESS n=%u ms=%u", (unsigned) stress_n,\n                                  (unsigned) ((time_us_64() - t0) / 1000ULL));\n            }\n        }\n    }\n#endif'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('sus=%u clat=%u st=%u cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d",',
     'sus=%u clat=%u st=%u cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d ccmd=%d",'),
    ('                              (unsigned) h.conn_count, (unsigned) remote_log_heap_used(),\n                              remote_log_chip_temp_c());',
     '                              (unsigned) h.conn_count, (unsigned) remote_log_heap_used(),\n                              remote_log_chip_temp_c(),\n                              // 【2026-11-13】HCI コマンドクレジットの残量 (1=送れる)\n                              hci_can_send_command_packet_now() ? 1 : 0);'),
    ('#include "remote_log.h"',
     '#include "remote_log.h"\n#include "hci.h"  // 【2026-11-13】hci_can_send_command_packet_now() の観測用'),
])


# --- 2026-11-13: FLASH_STRESS_MS オプション ---
patch(WT + '/firmware/CMakeLists.txt', [
    ('option(BLE_LAT_WATCH_DISABLE "Disable the LAT-HIGH proactive reconnect (wake54)" OFF)',
     'option(BLE_LAT_WATCH_DISABLE "Disable the LAT-HIGH proactive reconnect (wake54)" OFF)\n# 【2026-11-13】Flash 書き込みストレス (検証専用)。0 で無効、ミリ秒で間隔指定\nset(FLASH_STRESS_MS 0 CACHE STRING "Force a TLV flash write every N ms (diagnostic)")'),
    ('    if(BLE_LAT_WATCH_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LAT_WATCH_ENABLE=0)\n    endif()',
     '    if(BLE_LAT_WATCH_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LAT_WATCH_ENABLE=0)\n    endif()\n    if(NOT FLASH_STRESS_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC FLASH_STRESS_MS=${FLASH_STRESS_MS})\n    endif()'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(BLE_LAT_WATCH_ENABLE) && !BLE_LAT_WATCH_ENABLE\n    // 【2026-11-12】LAT-HIGH 自発再接続を無効化したビルド (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT lat_watch=off");\n#endif',
     '#if defined(BLE_LAT_WATCH_ENABLE) && !BLE_LAT_WATCH_ENABLE\n    // 【2026-11-12】LAT-HIGH 自発再接続を無効化したビルド (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT lat_watch=off");\n#endif\n#if defined(FLASH_STRESS_MS) && FLASH_STRESS_MS > 0\n    // 【2026-11-13】Flash 書き込みストレス (検証専用)\n    remote_log_eventf("BUILD VARIANT flash_stress=%d", (int) FLASH_STRESS_MS);\n#endif'),
])


# --- 2026-11-13: IRQ 停止ストレス (STALL_EMU) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('#ifndef FLASH_STRESS_MS\n#define FLASH_STRESS_MS 0\n#endif',
     '#ifndef FLASH_STRESS_MS\n#define FLASH_STRESS_MS 0\n#endif\n// 【2026-11-13】IRQ 停止の周期 (ms) と停止時間 (us)。0 で無効\n#ifndef STALL_EMU_MS\n#define STALL_EMU_MS 0\n#endif\n#ifndef STALL_EMU_US\n#define STALL_EMU_US 10000\n#endif'),
    ('#if FLASH_STRESS_MS > 0\n    // 【2026-11-13】Flash 書き込みストレス (検証専用)',
     '#if STALL_EMU_MS > 0\n    // 【2026-11-13】IRQ 停止ストレス (検証専用・Flash 摩耗なし)。\n    // CYW43 のドライバは IRQ で動くので、IRQ を止めれば Flash 書き込み中と\n    // 同じ「ホストが止まる」状況を再現できる\n    {\n        static uint64_t next_stall_us = 0;\n        if (next_stall_us == 0) next_stall_us = now_us + (STALL_EMU_MS * 1000ULL);\n        if (now_us >= next_stall_us) {\n            next_stall_us = now_us + (STALL_EMU_MS * 1000ULL);\n            uint32_t irq_state = save_and_disable_interrupts();\n            uint64_t t0 = time_us_64();\n            while ((time_us_64() - t0) < STALL_EMU_US) {\n                tight_loop_contents();\n            }\n            restore_interrupts(irq_state);\n            remote_log_eventf("BT STALL-EMU ms=%u us=%u", (unsigned) STALL_EMU_MS,\n                              (unsigned) STALL_EMU_US);\n        }\n    }\n#endif\n\n#if FLASH_STRESS_MS > 0\n    // 【2026-11-13】Flash 書き込みストレス (検証専用)'),
    ('#include "hardware/watchdog.h"',
     '#include "hardware/watchdog.h"\n#include "hardware/sync.h"  // IRQ 停止ストレスの計装用'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(FLASH_STRESS_MS) && FLASH_STRESS_MS > 0\n    // 【2026-11-13】Flash 書き込みストレス (検証専用)\n    remote_log_eventf("BUILD VARIANT flash_stress=%d", (int) FLASH_STRESS_MS);\n#endif',
     '#if defined(FLASH_STRESS_MS) && FLASH_STRESS_MS > 0\n    // 【2026-11-13】Flash 書き込みストレス (検証専用)\n    remote_log_eventf("BUILD VARIANT flash_stress=%d", (int) FLASH_STRESS_MS);\n#endif\n#if defined(STALL_EMU_MS) && STALL_EMU_MS > 0\n    // 【2026-11-13】IRQ 停止ストレス (検証専用)\n    remote_log_eventf("BUILD VARIANT stall_emu=%d/%d", (int) STALL_EMU_MS, (int) STALL_EMU_US);\n#endif'),
])

patch(WT + '/firmware/CMakeLists.txt', [
    ('set(FLASH_STRESS_MS 0 CACHE STRING "Force a TLV flash write every N ms (diagnostic)")',
     'set(FLASH_STRESS_MS 0 CACHE STRING "Force a TLV flash write every N ms (diagnostic)")\n# 【2026-11-13】IRQ 停止ストレス (検証専用)。0 で無効\nset(STALL_EMU_MS 0 CACHE STRING "Stop interrupts every N ms (diagnostic)")\nset(STALL_EMU_US 10000 CACHE STRING "Interrupt-off duration in us (diagnostic)")'),
    ('    if(NOT FLASH_STRESS_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC FLASH_STRESS_MS=${FLASH_STRESS_MS})\n    endif()',
     '    if(NOT FLASH_STRESS_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC FLASH_STRESS_MS=${FLASH_STRESS_MS})\n    endif()\n    if(NOT STALL_EMU_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC STALL_EMU_MS=${STALL_EMU_MS})\n        target_compile_definitions(remapper PUBLIC STALL_EMU_US=${STALL_EMU_US})\n    endif()'),
])


# --- 2026-11-13: コマンド衝突テスト (CMD_COLLIDE_US) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static void adv_set(int enable) {\n    adv_enable_req = enable;',
     '#ifndef CMD_COLLIDE_US\n#define CMD_COLLIDE_US 0\n#endif\n\nstatic void adv_set(int enable) {\n    adv_enable_req = enable;'),
    ('    } else {\n        adv_pending_since_us = 0;\n    }\n    gap_advertisements_enable(enable);\n}',
     '    } else {\n        adv_pending_since_us = 0;\n    }\n    gap_advertisements_enable(enable);\n#if CMD_COLLIDE_US > 0\n    // 【2026-11-13】衝突テスト (検証専用): コマンド送信直後に IRQ を止めて、\n    // 「応答が返る瞬間にホストが止まる」状況を確実に作る\n    {\n        uint32_t irq_state = save_and_disable_interrupts();\n        uint64_t t0 = time_us_64();\n        while ((time_us_64() - t0) < CMD_COLLIDE_US) {\n            tight_loop_contents();\n        }\n        restore_interrupts(irq_state);\n        remote_log_eventf("BT CMD-COLLIDE us=%u en=%d", (unsigned) CMD_COLLIDE_US, enable);\n    }\n#endif\n}'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(STALL_EMU_MS) && STALL_EMU_MS > 0\n    // 【2026-11-13】IRQ 停止ストレス (検証専用)\n    remote_log_eventf("BUILD VARIANT stall_emu=%d/%d", (int) STALL_EMU_MS, (int) STALL_EMU_US);\n#endif',
     '#if defined(STALL_EMU_MS) && STALL_EMU_MS > 0\n    // 【2026-11-13】IRQ 停止ストレス (検証専用)\n    remote_log_eventf("BUILD VARIANT stall_emu=%d/%d", (int) STALL_EMU_MS, (int) STALL_EMU_US);\n#endif\n#if defined(CMD_COLLIDE_US) && CMD_COLLIDE_US > 0\n    // 【2026-11-13】コマンド衝突テスト (検証専用)\n    remote_log_eventf("BUILD VARIANT cmd_collide=%d", (int) CMD_COLLIDE_US);\n#endif'),
])

patch(WT + '/firmware/CMakeLists.txt', [
    ('set(STALL_EMU_US 10000 CACHE STRING "Interrupt-off duration in us (diagnostic)")',
     'set(STALL_EMU_US 10000 CACHE STRING "Interrupt-off duration in us (diagnostic)")\n# 【2026-11-13】コマンド送信直後に IRQ を止める衝突テスト (検証専用)\nset(CMD_COLLIDE_US 0 CACHE STRING "Block interrupts right after sending an advertising command (diagnostic)")'),
    ('    if(NOT STALL_EMU_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC STALL_EMU_MS=${STALL_EMU_MS})\n        target_compile_definitions(remapper PUBLIC STALL_EMU_US=${STALL_EMU_US})\n    endif()',
     '    if(NOT STALL_EMU_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC STALL_EMU_MS=${STALL_EMU_MS})\n        target_compile_definitions(remapper PUBLIC STALL_EMU_US=${STALL_EMU_US})\n    endif()\n    if(NOT CMD_COLLIDE_US STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC CMD_COLLIDE_US=${CMD_COLLIDE_US})\n    endif()'),
])


# --- 2026-11-13: ログ 1 行の上限を 384 に拡大 (HB の末尾が切れる対策) ---
patch(WT + '/firmware/src/remote_log.cc', [
    ('#define RLOG_LINE_MAX 256',
     '// 【2026-11-13】1 行の上限。HB 行が 257 文字に育って 256 で切れ、\n// 末尾の ccmd= が欠けていた。データグラム上限 512 - プレフィックス 16 = 496 に\n// 収まる範囲で広げる\n#define RLOG_LINE_MAX 384'),
])


# --- 2026-11-13: 衝突テストを切断コマンドにも適用 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('                gap_disconnect(con_handle);\n                return;\n            }\n        }\n#endif',
     '                gap_disconnect(con_handle);\n#if CMD_COLLIDE_US > 0\n                // 【2026-11-13】衝突テスト: 切断コマンドの応答中に IRQ を止める\n                {\n                    uint32_t irq_state = save_and_disable_interrupts();\n                    uint64_t t0 = time_us_64();\n                    while ((time_us_64() - t0) < CMD_COLLIDE_US) {\n                        tight_loop_contents();\n                    }\n                    restore_interrupts(irq_state);\n                    remote_log_eventf("BT CMD-COLLIDE us=%u en=disc",\n                                      (unsigned) CMD_COLLIDE_US);\n                }\n#endif\n                return;\n            }\n        }\n#endif'),
])


# --- 2026-11-13: USB の消費電流申告を 500mA に (6 箇所すべて) ---
# patch() は 1 箇所しか置換できないので、直接置換する
_path = WT + '/firmware/src/tinyusb_stuff.cc'
_t = open(_path).read()
assert _t.count(', 100),') == 6, _t.count(', 100),')
open(_path, "w").write(_t.replace(", 100),", ", 500),"))


# --- 2026-11-13: HB 5 秒 / ALIVE 30 秒 ---
patch(WT + '/firmware/src/remote_log.cc', [
    ('#ifndef RLOG_BLE_HB_MS\n#define RLOG_BLE_HB_MS 15000 // BLE ヘルス行の周期 (変化が無ければ接続中のみ)\n#endif',
     '#ifndef RLOG_BLE_HB_MS\n// 【2026-11-13】5 秒に短縮。膠着の前後を細かく見たい行なので ALIVE より優先する\n#define RLOG_BLE_HB_MS 5000 // BLE ヘルス行の周期 (変化が無ければ接続中のみ)\n#endif\n#ifndef RLOG_ALIVE_MS\n// 【2026-11-13】5 秒 → 30 秒。RSSI などの緩やかな指標しか載っていない\n#define RLOG_ALIVE_MS 30000\n#endif'),
    ('    next_ping_us = time_us_64() + 5000000ULL;',
     '    next_ping_us = time_us_64() + (RLOG_ALIVE_MS * 1000ULL);'),
])


# --- 2026-11-14: 接続成立時に tx_stalled を解除 (USB 固定の循環を断つ) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('            ble_reboot_at_us = 0;\n            proact_pending_us = 0;\n            hci_recycle_done = false;\n        }\n        was_connected = connected_now;',
     '            ble_reboot_at_us = 0;\n            proact_pending_us = 0;\n            hci_recycle_done = false;\n            // 【2026-11-14】接続が成立したら tx_stalled を解除する。\n            // 残っていると転送先が USB に固定され、BLE では一度も送らないため\n            // 「送信成功で解除」の条件が永久に成立しない\n            health_tx_stalled = false;\n        }\n        was_connected = connected_now;'),
])


# --- 2026-11-14: 膠着の再現テスト (REPRO_CYCLE_MS) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('#ifndef CMD_COLLIDE_US\n#define CMD_COLLIDE_US 0\n#endif',
     '#ifndef CMD_COLLIDE_US\n#define CMD_COLLIDE_US 0\n#endif\n// 【2026-11-14】再現テスト (検証専用): 一定周期で「切断 → 再広告」を繰り返す。0 で無効\n#ifndef REPRO_CYCLE_MS\n#define REPRO_CYCLE_MS 0\n#endif'),
    ('#if BLE_DEAD_DETECT_ENABLE\n    // 【2026-11-12】広告が出ないまま居座る状態（＝チップが HCI を受け付けない）を検出し、',
     '#if REPRO_CYCLE_MS > 0\n    // 【2026-11-14】再現テスト: 切断と再広告を交互に繰り返す\n    {\n        static uint64_t next_repro_us = 0;\n        static uint32_t repro_n = 0;\n        if (next_repro_us == 0) next_repro_us = now_us + 10000000ULL;\n        if (now_us >= next_repro_us) {\n            next_repro_us = now_us + (REPRO_CYCLE_MS * 1000ULL);\n            repro_n++;\n            if (con_handle != HCI_CON_HANDLE_INVALID) {\n                remote_log_eventf("BT REPRO n=%u disc up=%us", (unsigned) repro_n,\n                                  (unsigned) (now_us / 1000000ULL));\n                gap_disconnect(con_handle);\n            } else {\n                remote_log_eventf("BT REPRO n=%u re-adv up=%us", (unsigned) repro_n,\n                                  (unsigned) (now_us / 1000000ULL));\n                gap_advertisements_enable(0);\n                adv_set(1);\n            }\n        }\n    }\n#endif\n\n#if BLE_DEAD_DETECT_ENABLE\n    // 【2026-11-12】広告が出ないまま居座る状態（＝チップが HCI を受け付けない）を検出し、'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(CMD_COLLIDE_US) && CMD_COLLIDE_US > 0\n    // 【2026-11-13】コマンド衝突テスト (検証専用)\n    remote_log_eventf("BUILD VARIANT cmd_collide=%d", (int) CMD_COLLIDE_US);\n#endif',
     '#if defined(CMD_COLLIDE_US) && CMD_COLLIDE_US > 0\n    // 【2026-11-13】コマンド衝突テスト (検証専用)\n    remote_log_eventf("BUILD VARIANT cmd_collide=%d", (int) CMD_COLLIDE_US);\n#endif\n#if defined(REPRO_CYCLE_MS) && REPRO_CYCLE_MS > 0\n    // 【2026-11-14】膠着の再現テスト (検証専用)\n    remote_log_eventf("BUILD VARIANT repro=%d", (int) REPRO_CYCLE_MS);\n#endif'),
])

patch(WT + '/firmware/CMakeLists.txt', [
    ('set(CMD_COLLIDE_US 0 CACHE STRING "Block interrupts right after sending an advertising command (diagnostic)")',
     'set(CMD_COLLIDE_US 0 CACHE STRING "Block interrupts right after sending an advertising command (diagnostic)")\n# 【2026-11-14】膠着の再現テスト (検証専用)\nset(REPRO_CYCLE_MS 0 CACHE STRING "Auto disconnect/re-advertise every N ms (repro test)")'),
    ('    if(NOT CMD_COLLIDE_US STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC CMD_COLLIDE_US=${CMD_COLLIDE_US})\n    endif()',
     '    if(NOT CMD_COLLIDE_US STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC CMD_COLLIDE_US=${CMD_COLLIDE_US})\n    endif()\n    if(NOT REPRO_CYCLE_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC REPRO_CYCLE_MS=${REPRO_CYCLE_MS})\n    endif()'),
])


# --- 2026-11-14: 再現テスト (送信し続ける版 REPRO_FLOOD_MS) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('#ifndef REPRO_CYCLE_MS\n#define REPRO_CYCLE_MS 0\n#endif',
     '#ifndef REPRO_CYCLE_MS\n#define REPRO_CYCLE_MS 0\n#endif\n// 【2026-11-14】再現テスト (検証専用): 一定周期でゼロ移動のマウスレポートを送り続け、\n// 「ずっと使っている」状態を合成する。0 で無効\n#ifndef REPRO_FLOOD_MS\n#define REPRO_FLOOD_MS 0\n#endif'),
    ('#if REPRO_CYCLE_MS > 0\n    // 【2026-11-14】再現テスト: 切断と再広告を交互に繰り返す',
     '#if REPRO_FLOOD_MS > 0\n    // 【2026-11-14】再現テスト: ゼロ移動のマウスレポートを送り続ける\n    if (ble_hid_is_connected() && !ble_hid_is_tx_stalled()) {\n        static uint64_t next_flood_us = 0;\n        if (next_flood_us == 0) next_flood_us = now_us + (REPRO_FLOOD_MS * 1000ULL);\n        if (now_us >= next_flood_us) {\n            next_flood_us = now_us + (REPRO_FLOOD_MS * 1000ULL);\n            uint8_t zero_mouse[9] = {0};\n            ble_hid_send_report(1, zero_mouse, sizeof(zero_mouse));\n        }\n    }\n#endif\n\n#if REPRO_CYCLE_MS > 0\n    // 【2026-11-14】再現テスト: 切断と再広告を交互に繰り返す'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('#if defined(REPRO_CYCLE_MS) && REPRO_CYCLE_MS > 0\n    // 【2026-11-14】膠着の再現テスト (検証専用)\n    remote_log_eventf("BUILD VARIANT repro=%d", (int) REPRO_CYCLE_MS);\n#endif',
     '#if defined(REPRO_CYCLE_MS) && REPRO_CYCLE_MS > 0\n    // 【2026-11-14】膠着の再現テスト (検証専用)\n    remote_log_eventf("BUILD VARIANT repro=%d", (int) REPRO_CYCLE_MS);\n#endif\n#if defined(REPRO_FLOOD_MS) && REPRO_FLOOD_MS > 0\n    // 【2026-11-14】膠着の再現テスト (送信し続ける版)\n    remote_log_eventf("BUILD VARIANT repro_flood=%d", (int) REPRO_FLOOD_MS);\n#endif'),
])

patch(WT + '/firmware/CMakeLists.txt', [
    ('set(REPRO_CYCLE_MS 0 CACHE STRING "Auto disconnect/re-advertise every N ms (repro test)")',
     'set(REPRO_CYCLE_MS 0 CACHE STRING "Auto disconnect/re-advertise every N ms (repro test)")\n# 【2026-11-14】再現テスト: 一定周期でゼロ移動マウスレポートを送り続ける\nset(REPRO_FLOOD_MS 0 CACHE STRING "Continuously send zero-move mouse reports every N ms (repro test)")'),
    ('    if(NOT REPRO_CYCLE_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC REPRO_CYCLE_MS=${REPRO_CYCLE_MS})\n    endif()',
     '    if(NOT REPRO_CYCLE_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC REPRO_CYCLE_MS=${REPRO_CYCLE_MS})\n    endif()\n    if(NOT REPRO_FLOOD_MS STREQUAL "0")\n        target_compile_definitions(remapper PUBLIC REPRO_FLOOD_MS=${REPRO_FLOOD_MS})\n    endif()'),
])


# --- 2026-11-14: 再現テストを送信キュー経由に変更 (過負荷の忠実化) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('#ifndef OR_BUFSIZE\n#define OR_BUFSIZE 8\n#endif\n#ifndef MAX_REPORT_SIZE\n#define MAX_REPORT_SIZE 64\n#endif\nextern uint8_t outgoing_reports[OR_BUFSIZE][MAX_REPORT_SIZE + 1];\nextern uint8_t or_head;\nextern uint8_t or_items;\n',
     '#ifndef OR_BUFSIZE\n#define OR_BUFSIZE 8\n#endif\n#ifndef MAX_REPORT_SIZE\n#define MAX_REPORT_SIZE 64\n#endif\nextern uint8_t outgoing_reports[OR_BUFSIZE][MAX_REPORT_SIZE + 1];\nextern uint8_t or_head;\nextern uint8_t or_tail; // 【2026-11-14】再現テストでキューに積むため\nextern uint8_t or_items;\n'),
    ('#if REPRO_FLOOD_MS > 0\n    // 【2026-11-14】再現テスト: ゼロ移動のマウスレポートを送り続ける\n    if (ble_hid_is_connected() && !ble_hid_is_tx_stalled()) {\n        static uint64_t next_flood_us = 0;\n        if (next_flood_us == 0) next_flood_us = now_us + (REPRO_FLOOD_MS * 1000ULL);\n        if (now_us >= next_flood_us) {\n            next_flood_us = now_us + (REPRO_FLOOD_MS * 1000ULL);\n            uint8_t zero_mouse[9] = {0};\n            ble_hid_send_report(1, zero_mouse, sizeof(zero_mouse));\n        }\n    }\n#endif',
     '#if REPRO_FLOOD_MS > 0\n    // 【2026-11-14】再現テスト (改): ゼロ移動のマウスレポートを**送信キューに積む**。\n    // 直接 ble_hid_send_report を叩くと許可待ちで自分自身が blk に計上され、\n    // 「過負荷」ではなく「壊れた送信者」になってしまう (in=0 でも blk が増えた)。\n    // キュー経由なら通常のペーシングで送られ、本物の入力と競合したときだけ溢れる\n    if (ble_hid_is_connected() && !ble_hid_is_tx_stalled()) {\n        static uint64_t next_flood_us = 0;\n        if (next_flood_us == 0) next_flood_us = now_us + (REPRO_FLOOD_MS * 1000ULL);\n        if (now_us >= next_flood_us) {\n            next_flood_us = now_us + (REPRO_FLOOD_MS * 1000ULL);\n            if (or_items == 0) { // 空のときだけ積む（自分でキューを埋めない）\n                memset(outgoing_reports[or_tail], 0, MAX_REPORT_SIZE + 1);\n                outgoing_reports[or_tail][0] = 1; // Report ID 1: Mouse (ゼロ移動)\n                or_tail = (uint8_t) ((or_tail + 1) % OR_BUFSIZE);\n                or_items++;\n            }\n        }\n    }\n#endif'),
])


# --- 2026-11-14: 送信キューの extern を前方に置く (再現テスト用) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('#include "hardware/sync.h"  // IRQ 停止ストレスの計装用',
     '#include "hardware/sync.h"  // IRQ 停止ストレスの計装用\n\n// 【2026-11-14】送信キュー (再現テストで積むため)\n#ifndef OR_BUFSIZE\n#define OR_BUFSIZE 8\n#endif\n#ifndef MAX_REPORT_SIZE\n#define MAX_REPORT_SIZE 64\n#endif\nextern uint8_t outgoing_reports[OR_BUFSIZE][MAX_REPORT_SIZE + 1];\nextern uint8_t or_head;\nextern uint8_t or_tail; // 【2026-11-14】再現テストでキューに積むため\nextern uint8_t or_items;\n'),
])

# --- 2026-11-14: 送信失敗時にレポートを捨てない (キー固着の防止) ---
patch(WT + '/firmware/src/remapper.cc', [
    ('    bool sent = false;\n    if (our_descriptor == &our_descriptors[our_descriptor_number]) {\n        sent = do_send_report(0, outgoing_reports[or_head], report_sizes[report_id] + 1);\n    }\n\n    // XXX even if not sent?\n    or_head = (or_head + 1) % OR_BUFSIZE;\n    or_items--;',
     '    bool sent = false;\n    if (our_descriptor == &our_descriptors[our_descriptor_number]) {\n        sent = do_send_report(0, outgoing_reports[or_head], report_sizes[report_id] + 1);\n        if (!sent) {\n            // 【2026-11-14】送れなかったらキューに残して次のスロットで再試行する。\n            // 以前は成否に関わらず pop していたため、キーボードの key-up が\n            // 捨てられるとホスト側でキーが押しっぱなしになった\n            return false;\n        }\n    }\n\n    or_head = (or_head + 1) % OR_BUFSIZE;\n    or_items--;'),
])

# --- 2026-11-14: ble_hid_send_report を bool 化 + flood を「操作中は休む」 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('#ifndef REPRO_FLOOD_MS\n#define REPRO_FLOOD_MS 0\n#endif',
     '#ifndef REPRO_FLOOD_MS\n#define REPRO_FLOOD_MS 0\n#endif\n#ifndef REPRO_FLOOD_IDLE_MS\n// 【2026-11-14】人間の入力からこの時間が経つまで flood を止める。\n// 使っている最中にダミーが送信キューを奪うと、タイピングが遅延・欠落する\n#define REPRO_FLOOD_IDLE_MS 2000\n#endif\n\n// 【2026-11-14】人間の最終操作時刻 (remapper が更新する)\nextern volatile uint64_t last_real_ingest_us;'),
    ('void ble_hid_send_report(uint8_t report_id, const uint8_t* data, uint8_t len) {\n    if (current_state != BLE_STATE_CONNECTED || con_handle == HCI_CON_HANDLE_INVALID) {\n        health_skip_state++;\n        return;\n    }\n\n    // 【BL-15】暗号化完了 かつ 該当レポート購読完了を厳密にチェック\n    if (!ble_encrypted) {\n        health_skip_enc++;\n        return;\n    }\n    if (report_id == 2 && !ble_kbd_ready) {\n        health_skip_ready++;\n        return;\n    }      // Report ID 2: Keyboard\n    if (report_id == 1 && !ble_mouse_ready) {\n        health_skip_ready++;\n        return;\n    }    // Report ID 1: Mouse\n    if (report_id == 3 && !ble_consumer_ready) {\n        health_skip_ready++;\n        return;\n    } // Report ID 3: Consumer (BL-12)\n    if (report_id != 1 && report_id != 2 && report_id != 3) return;\n\n    if (!ble_can_send) {\n        health_blocked++; // フロー制御待ちで捨てた (ウェッジ時に増える)\n        return;\n    }\n    if (credit_stall) {\n        // クレジットが返らない間は 1 秒に 1 回だけ試す。0x57 の連打を止める\n        uint64_t nowp = time_us_64();\n        if (nowp < credit_stall_next_probe_us) {\n            health_blocked++;\n            return;\n        }\n        credit_stall_next_probe_us = nowp + 1000000ULL;\n    }\n\n    ble_lock();\n\n    oled_notify_tx();\n    uint8_t status = hids_device_send_input_report_for_id(con_handle, report_id, (uint8_t*)data, len);\n    if (status == ERROR_CODE_SUCCESS) {\n        // 「放置 -> 触った」遷移のマーカー (直後に DISC が出れば引き金が再開だと分かる)\n        static uint64_t last_send_us = 0;\n        const uint64_t now_us = time_us_64();\n        if (last_send_us != 0 && (now_us - last_send_us) < 2000ULL) {\n            health_burst++;\n        }\n        if (last_send_us != 0 && (now_us - last_send_us) >= 10000000ULL) {\n            remote_log_eventf("BT RESUME gap=%us", (unsigned) ((now_us - last_send_us) / 1000000ULL));\n            last_resume_us = now_us;\n        }\n        last_send_us = now_us;\n        health_ok++;\n        health_last_ok_us = now_us;\n        health_acl_run = 0; // 通ったので連続 0x57 は途切れた\n    } else if (status == 0x57) { // BTSTACK_ACL_BUFFERS_FULL: 受理されず再要求になる\n        health_acl_full++;\n        // 2026-11-01 修正: この 1 行が wake37 のミラーで欠けており、aclrun が\n        // 常に 0 のまま = 0x57 ストーム検知が一度も動かなかった\n        if (health_acl_run < 0xFFFF) health_acl_run++;\n    }\n    if (status == ERROR_CODE_SUCCESS || status == 0x57) { // 0x57: BTSTACK_ACL_BUFFERS_FULL\n        ble_can_send = false;\n        btstack_run_loop_remove_timer(&can_send_timeout_timer);\n        btstack_run_loop_set_timer_handler(&can_send_timeout_timer, can_send_timeout_handler);\n        btstack_run_loop_set_timer(&can_send_timeout_timer, 2000); // 2秒の安全ウォッチドッグ\n        btstack_run_loop_add_timer(&can_send_timeout_timer);\n        can_send_req_us = time_us_64();\n        uint8_t req_err = hids_device_request_can_send_now_event(con_handle);\n        if (req_err != ERROR_CODE_SUCCESS) {\n            can_send_req_us = 0;\n            ble_can_send = true;\n            btstack_run_loop_remove_timer(&can_send_timeout_timer);\n        }\n    } else {\n        printf("[BLE-ERR] send_report id=%d len=%d status=0x%02X\\r\\n", report_id, len, status);\n        ble_can_send = true;\n    }\n\n    ble_unlock();\n}\n\n',
     'bool ble_hid_send_report(uint8_t report_id, const uint8_t* data, uint8_t len) {\n    // 【2026-11-14】受理されたかを返す。false なら呼び出し側 (remapper) が\n    // キューに残して次のスロットで再試行する。以前は void で常に成功扱い\n    // だったため、key-up が捨てられても検出できずキーが固着した\n    if (current_state != BLE_STATE_CONNECTED || con_handle == HCI_CON_HANDLE_INVALID) {\n        health_skip_state++;\n        return false;\n    }\n\n    // 【BL-15】暗号化完了 かつ 該当レポート購読完了を厳密にチェック\n    if (!ble_encrypted) {\n        health_skip_enc++;\n        return false;\n    }\n    if (report_id == 2 && !ble_kbd_ready) {      // Report ID 2: Keyboard\n        health_skip_ready++;\n        return false;\n    }\n    if (report_id == 1 && !ble_mouse_ready) {    // Report ID 1: Mouse\n        health_skip_ready++;\n        return false;\n    }\n    if (report_id == 3 && !ble_consumer_ready) { // Report ID 3: Consumer (BL-12)\n        health_skip_ready++;\n        return false;\n    }\n    if (report_id != 1 && report_id != 2 && report_id != 3) return false;\n\n    if (!ble_can_send) {\n        health_blocked++; // フロー制御待ち (呼び出し側がキューに残して再試行する)\n        return false;\n    }\n    if (credit_stall) {\n        // クレジットが返らない間は 1 秒に 1 回だけ試す。0x57 の連打を止める\n        uint64_t nowp = time_us_64();\n        if (nowp < credit_stall_next_probe_us) {\n            health_blocked++;\n            return false;\n        }\n        credit_stall_next_probe_us = nowp + 1000000ULL;\n    }\n\n    ble_lock();\n\n    oled_notify_tx();\n    uint8_t status = hids_device_send_input_report_for_id(con_handle, report_id, (uint8_t*)data, len);\n    if (status == ERROR_CODE_SUCCESS) {\n        // 「放置 -> 触った」遷移のマーカー (直後に DISC が出れば引き金が再開だと分かる)\n        static uint64_t last_send_us = 0;\n        const uint64_t now_us = time_us_64();\n        if (last_send_us != 0 && (now_us - last_send_us) < 2000ULL) {\n            health_burst++;\n        }\n        if (last_send_us != 0 && (now_us - last_send_us) >= 10000000ULL) {\n            remote_log_eventf("BT RESUME gap=%us", (unsigned) ((now_us - last_send_us) / 1000000ULL));\n            last_resume_us = now_us;\n        }\n        last_send_us = now_us;\n        health_ok++;\n        health_last_ok_us = now_us;\n        health_acl_run = 0; // 通ったので連続 0x57 は途切れた\n    } else if (status == 0x57) { // BTSTACK_ACL_BUFFERS_FULL: 受理されず再要求になる\n        health_acl_full++;\n        // 2026-11-01 修正: この 1 行が wake37 のミラーで欠けており、aclrun が\n        // 常に 0 のまま = 0x57 ストーム検知が一度も動かなかった\n        if (health_acl_run < 0xFFFF) health_acl_run++;\n    }\n    if (status == ERROR_CODE_SUCCESS || status == 0x57) { // 0x57: BTSTACK_ACL_BUFFERS_FULL\n        ble_can_send = false;\n        btstack_run_loop_remove_timer(&can_send_timeout_timer);\n        btstack_run_loop_set_timer_handler(&can_send_timeout_timer, can_send_timeout_handler);\n        btstack_run_loop_set_timer(&can_send_timeout_timer, 2000); // 2秒の安全ウォッチドッグ\n        btstack_run_loop_add_timer(&can_send_timeout_timer);\n        can_send_req_us = time_us_64();\n        uint8_t req_err = hids_device_request_can_send_now_event(con_handle);\n        if (req_err != ERROR_CODE_SUCCESS) {\n            can_send_req_us = 0;\n            ble_can_send = true;\n            btstack_run_loop_remove_timer(&can_send_timeout_timer);\n        }\n    } else {\n        printf("[BLE-ERR] send_report id=%d len=%d status=0x%02X\\r\\n", report_id, len, status);\n        ble_can_send = true;\n    }\n\n    ble_unlock();\n    return status == ERROR_CODE_SUCCESS;\n}\n\n'),
    ('    if (ble_hid_is_connected() && !ble_hid_is_tx_stalled()) {\n        static uint64_t next_flood_us = 0;',
     '    // 直近 REPRO_FLOOD_IDLE_MS に本物の入力があれば flood は休む\n    // (使っている間は通常のペーシングだけ = タイピングを邪魔しない)\n    const bool flood_idle =\n        (last_real_ingest_us == 0) ||\n        ((now_us - last_real_ingest_us) > (REPRO_FLOOD_IDLE_MS * 1000ULL));\n    if (flood_idle && ble_hid_is_connected() && !ble_hid_is_tx_stalled()) {\n        static uint64_t next_flood_us = 0;'),
    ('    ble_hid_send_report(report_id, report_data, report_len);\n    return true;',
     '    // 【2026-11-14】受理されたかを返す。false なら remapper が再試行する\n    return ble_hid_send_report(report_id, report_data, report_len);'),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ('void ble_hid_send_report(uint8_t report_id, const uint8_t* data, uint8_t len);',
     '// 【2026-11-14】受理されたか (true) / されなかったか (false) を返す。\n// false のとき remapper 側はキューに残して再試行する (キー固着の防止)\nbool ble_hid_send_report(uint8_t report_id, const uint8_t* data, uint8_t len);'),
    ('static inline void ble_hid_send_report(uint8_t report_id, const uint8_t* data, uint8_t len) {\n    (void)report_id; (void)data; (void)len;\n}',
     'static inline bool ble_hid_send_report(uint8_t report_id, const uint8_t* data, uint8_t len) {\n    (void)report_id; (void)data; (void)len;\n    return false;\n}'),
])

patch(WT + '/firmware/src/remapper.cc', [
    ('volatile uint8_t last_ingest_protocol = 0;',
     'volatile uint8_t last_ingest_protocol = 0;\n\n// 【2026-11-14】人間が実際に操作した最終時刻。再現テスト (REPRO_FLOOD_MS) が\n// 「使っている最中にキューを奪う」のを避けるためのゲートに使う\nvolatile uint64_t last_real_ingest_us = 0;'),
])

patch(WT + '/firmware/src/remapper_single.cc', [
    ('        reports_received = true;\n        {\n            uint16_t itf',
     '        reports_received = true;\n        last_real_ingest_us = time_us_64(); // 【2026-11-14】人間の操作時刻 (flood のゲート用)\n        {\n            uint16_t itf'),
])

patch(WT + '/firmware/src/remapper.h', [
    ('extern volatile uint8_t last_ingest_protocol;',
     'extern volatile uint8_t last_ingest_protocol;\n\n// 【2026-11-14】人間の最終操作時刻 (µs)。再現テストの flood を「操作中は休む」ために使う\nextern volatile uint64_t last_real_ingest_us;'),
])


# --- 2026-11-15: PARAM-REQ の A/B スイッチ (CMake) ---
patch(WT + '/firmware/CMakeLists.txt', [
    ('option(BLE_LAT_WATCH_DISABLE "Disable the LAT-HIGH proactive reconnect (wake54)" OFF)',
     'option(BLE_LAT_WATCH_DISABLE "Disable the LAT-HIGH proactive reconnect (wake54)" OFF)\n'
     '# 【2026-11-15】接続パラメータ再要求 (PARAM-REQ) の A/B 用。\n'
     '# これが st=100 (監視 1 秒) を st=400 (4 秒) に戻す唯一の防御なので、\n'
     '# OFF にすると 1 秒タイムアウトで切断されやすくなる見込み (因果の確定用)\n'
     'option(BLE_PARAM_REQ_DISABLE "Disable the connection parameter re-request (A/B experiment)" OFF)'),
    ('    if(BLE_LAT_WATCH_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LAT_WATCH_ENABLE=0)\n    endif()',
     '    if(BLE_LAT_WATCH_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_LAT_WATCH_ENABLE=0)\n    endif()\n'
     '    if(BLE_PARAM_REQ_DISABLE)\n        target_compile_definitions(remapper PUBLIC BLE_PARAM_REQ_ENABLE=0)\n    endif()'),
])

# --- 2026-11-15: BLE RSSI / 最後の HCI イベント / HCI レート + PARAM-REQ A/B + omax 修正 ---
patch(WT + '/firmware/src/ble_hid.h', [
    ('    uint32_t conn_count;\n    uint64_t last_ok_us; // 最後に受理された通知の時刻 (0 = まだ)',
     '    uint32_t conn_count;\n    uint64_t last_ok_us; // 最後に受理された通知の時刻 (0 = まだ)\n    // 【2026-11-15】BLE リンクの RSSI (dBm)。これまで rssi= は Wi-Fi の値で、\n    // BLE 側は一度も測っていなかった (電波起因かチップ起因かを区別できなかった)。\n    // 127 = 未取得\n    int8_t rssi;\n    // 【2026-11-15】最後に受けた実 HCI イベントコード (hci_idle が伸びたとき\n    // 「何が最後だったか」を見る。0 = まだ受信していない)\n    uint8_t last_hci_event;\n    // HCI イベント総数 (HB 側で差分を取り、1 秒あたりの到着数を見る)\n    uint32_t hci_events;'),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint64_t health_last_hci_us = 0;',
     'static volatile uint64_t health_last_hci_us = 0;\n// 【2026-11-15】BLE リンクの RSSI。今まで rssi= は Wi-Fi の値で、BLE 側は\n// 未知だった (電波起因かチップ起因かを切り分けられなかった)\nstatic volatile int8_t health_ble_rssi = 127; // 127 = 未取得\n// 【2026-11-15】最後に受けた実 HCI イベントコード (0x60 未満のみ)\nstatic volatile uint8_t health_last_hci_event = 0;\n// HCI イベント総数。HB 側で差分を取り 1 秒あたりの到着数を見る\nstatic volatile uint32_t health_hci_events = 0;\nstatic uint64_t next_rssi_read_us = 0;'),
    ('    if (packet_type == HCI_EVENT_PACKET) health_last_hci_us = time_us_64();\n    if (packet_type != HCI_EVENT_PACKET) return;\n\n    uint8_t event = hci_event_packet_get_type(packet);',
     '    if (packet_type != HCI_EVENT_PACKET) return;\n\n    uint8_t event = hci_event_packet_get_type(packet);\n    // 【2026-11-15】生存確認は「実 HCI イベント (0x60 未満)」だけを数える。\n    // 0x60 以上は BTstack の内部イベント (STATE 通知など) なので、これを混ぜると\n    // チップが黙っていても hci_idle が伸びず、膠着の検知が誤魔化される。\n    // ヘッダの「HCI イベントが来ているか」の計装は元の位置にあったが、\n    // 0x60 以上を除外するためここへ移した\n    if (event < 0x60) {\n        health_last_hci_us = time_us_64();\n        health_hci_events++;\n        health_last_hci_event = event;\n    }'),
    ('        case HCI_EVENT_COMMAND_COMPLETE: {',
     '        // 【2026-11-15】BLE リンクの RSSI (gap_read_rssi の応答)。\n        // BTstack が GAP_EVENT_RSSI_MEASUREMENT (0xDE) として上げてくる\n        case GAP_EVENT_RSSI_MEASUREMENT: {\n            health_ble_rssi = (int8_t) gap_event_rssi_measurement_get_rssi(packet);\n            break;\n        }\n\n        case HCI_EVENT_COMMAND_COMPLETE: {'),
    ('    out->conn_count = health_conn_count;',
     '    out->conn_count = health_conn_count;\n    out->rssi = health_ble_rssi;\n    out->last_hci_event = health_last_hci_event;\n    out->hci_events = health_hci_events;'),
    ('        // 【2026-11-03】lat 高止まりでの自発再接続。',
     '        // 【2026-11-15】BLE リンクの RSSI を取得する。\n        // 【2026-11-16】取得周期を 5 秒 → 1 秒に短縮。HB の区間が 5 秒なので、\n        // 5 秒周期では区間あたり 1 サンプルしか入らず「最小=最大=直近」となり、\n        // フェージングを見る意味が無かった (実測: 全区間で 3 値が同一)\n        if (connected_now && con_handle != HCI_CON_HANDLE_INVALID &&\n            !ctrl_reset_pending && !health_tx_stalled &&\n            (int64_t) (now_us - next_rssi_read_us) >= 0) {\n            next_rssi_read_us = now_us + 1000000ULL;\n            gap_read_rssi(con_handle);\n        }\n\n        // 【2026-11-03】lat 高止まりでの自発再接続。'),
    ('#ifndef BLE_LAT_WATCH_ENABLE\n#define BLE_LAT_WATCH_ENABLE 1\n#endif',
     '#ifndef BLE_LAT_WATCH_ENABLE\n#define BLE_LAT_WATCH_ENABLE 1\n#endif\n\n// 【2026-11-15】接続パラメータ再要求の A/B 用スイッチ。\n// -DBLE_PARAM_REQ_DISABLE=ON で PARAM-REQ を撃たなくなる。\n// 「守り手として効いているのか / 実は不要なのか」を実機で確定させるための実験\n#ifndef BLE_PARAM_REQ_ENABLE\n#define BLE_PARAM_REQ_ENABLE 1\n#endif'),
    ('        if (connected_now && ble_conn_latency > 0 && param_req_count < 3 &&\n            (now_us - last_param_req_us) >= 30000000ULL &&\n            (last_resume_us == 0 || (now_us - last_resume_us) >= 60000000ULL)) {',
     '        if (BLE_PARAM_REQ_ENABLE && connected_now && ble_conn_latency > 0 &&\n            param_req_count < 3 &&\n            (now_us - last_param_req_us) >= 30000000ULL &&\n            (last_resume_us == 0 || (now_us - last_resume_us) >= 60000000ULL)) {'),
    ('remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d ccmd=%d",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi(), (unsigned) health_conn_count,\n                              (unsigned) remote_log_heap_used(), remote_log_chip_temp_c(),\n                              hci_can_send_command_packet_now() ? 1 : 0);',
     'remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d ccmd=%d brssi=%d hev=0x%02X",\n                              consecutive_can_send_timeouts, (unsigned) hci_idle,\n                              (unsigned) cp_idle, (unsigned) remote_log_tx_age_ms(),\n                              remote_log_last_rssi(), (unsigned) health_conn_count,\n                              (unsigned) remote_log_heap_used(), remote_log_chip_temp_c(),\n                              hci_can_send_command_packet_now() ? 1 : 0,\n                              // 【2026-11-15】BLE 側 RSSI と最後の実 HCI イベント\n                              (int) health_ble_rssi, (unsigned) health_last_hci_event);'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('static uint32_t ble_hb_loops = 0;',
     'static uint32_t ble_hb_loops = 0;\n// 【2026-11-15】直近 HB 時点の HCI イベント総数 (到着レートを出すため)\nstatic uint32_t ble_hb_hci = 0;'),
    ('        const uint32_t omax_ms = tx_max_ms;',
     '        // 【2026-11-15】HCI イベントの到着レート (件/秒)。\n        // 正常時は毎秒数十件。0 に落ちる瞬間が「チップが黙る」始まり\n        const uint32_t hci_delta = h.hci_events - ble_hb_hci;\n        const uint32_t hcir = (RLOG_BLE_HB_MS > 0)\n                                  ? (uint32_t) (((uint64_t) hci_delta * 1000ULL) / RLOG_BLE_HB_MS)\n                                  : 0;\n        ble_hb_hci = h.hci_events;\n        const uint32_t omax_ms = tx_max_ms;'),
    ('    {\n        const uint32_t in_sec = mouse_ingest_count - in_per_sec_mark;\n        in_per_sec_mark = mouse_ingest_count;\n        if (in_sec >= 10) {\n            dense_until_us = now_us + 1500000ULL;\n        }\n    }',
     '    // 【2026-11-15】この秒に入る前から「連続操作中」だったか。\n    // omax はこのフラグが立っている間だけ記録する\n    const bool dense_before = (now_us < dense_until_us);\n    {\n        const uint32_t in_sec = mouse_ingest_count - in_per_sec_mark;\n        in_per_sec_mark = mouse_ingest_count;\n        if (in_sec >= 10) {\n            dense_until_us = now_us + 1500000ULL;\n        }\n    }'),
    ('        if (connected && ever && tx_ms != 0xFFFFFFFFu && tx_ms < 5000u && tx_ms > tx_max_ms) {\n            tx_max_ms = tx_ms;\n        }',
     '        // 【2026-11-15 修正】5 秒未満でも「休憩明けの 1 発目」は omax に入れない。\n        // 1〜5 秒手を止めてから動かした値を拾うと、休憩を「詰まり」と誤読する\n        // (omax>=1000ms の 15 件すべてが放置明け・burst=0 だった)\n        if (connected && ever && dense_before && tx_ms != 0xFFFFFFFFu && tx_ms < 5000u && tx_ms > tx_max_ms) {\n            tx_max_ms = tx_ms;\n        }'),
    ('cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d ccmd=%d",',
     'cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d ccmd=%d brssi=%d hev=0x%02X hcir=%u",'),
    ('                              hci_can_send_command_packet_now() ? 1 : 0);',
     '                              hci_can_send_command_packet_now() ? 1 : 0,\n                              // 【2026-11-15】BLE 側の電波 / 最後の HCI イベント\n                              (int) h.rssi, (unsigned) h.last_hci_event,\n                              (unsigned) hcir);'),
    ('#if defined(BLE_LAT_WATCH_ENABLE) && !BLE_LAT_WATCH_ENABLE',
     '#if defined(BLE_PARAM_REQ_ENABLE) && !BLE_PARAM_REQ_ENABLE\n    // 【2026-11-15】接続パラメータ再要求を無効化した A/B ビルド (焼き間違い検出)\n    remote_log_eventf("BUILD VARIANT param_req=off");\n#endif\n#if defined(BLE_LAT_WATCH_ENABLE) && !BLE_LAT_WATCH_ENABLE'),
])


# --- 2026-11-16: 接続パラメータの初期値取得と PARAM-REQ 条件の修正 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('                    bd_addr_t peer_addr;\n                    hci_subevent_le_connection_complete_get_peer_address(packet, peer_addr);',
     '                    // 【2026-11-16】接続直後のパラメータをここで確定させる。\n                    // これまで Connection Update Complete でしか設定していなかったため、\n                    // ホストが一度も更新を送ってこない接続 (実測: スロット 2 のピア) では\n                    // latency/timeout が 0 のまま = 「不明」になり、PARAM-REQ の\n                    // 発火条件 (latency > 0) が永久に偽になっていた\n                    ble_conn_interval = hci_subevent_le_connection_complete_get_conn_interval(packet);\n                    ble_conn_latency = hci_subevent_le_connection_complete_get_conn_latency(packet);\n                    ble_conn_timeout = hci_subevent_le_connection_complete_get_supervision_timeout(packet);\n                    remote_log_eventf("BT PARAM-INIT ci=%u lat=%u st=%u",\n                                      (unsigned) ble_conn_interval,\n                                      (unsigned) ble_conn_latency,\n                                      (unsigned) ble_conn_timeout);\n\n                    bd_addr_t peer_addr;\n                    hci_subevent_le_connection_complete_get_peer_address(packet, peer_addr);'),
    ('        if (BLE_PARAM_REQ_ENABLE && connected_now && ble_conn_latency > 0 &&\n            param_req_count < 3 &&',
     '        // 【2026-11-16】条件を「latency > 0」から「latency > 0 または\n        // timeout が 4 秒未満/不明」に広げた。latency が 0 でも supervision\n        // timeout が短ければ同じように切れるため、latency だけを見ると\n        // 要求が一度も出ない接続が生まれる (実測: スロット 2 は 0 回だった)\n        const bool param_needs_fix = (ble_conn_latency > 0) || (ble_conn_timeout < 400);\n        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&\n            param_req_count < 3 &&'),
    ('        case HCI_EVENT_DISCONNECTION_COMPLETE: {\n            ble_conn_latency = 0;\n            ble_conn_timeout = 0;',
     '        case HCI_EVENT_DISCONNECTION_COMPLETE: {\n            // 【2026-11-16】interval もリセットする。残すとスロットを跨いだ\n            // 前の接続の値でペーシング (interval - 500us) を計算してしまい、\n            // 実際の接続間隔と食い違う\n            ble_conn_interval = 0;\n            ble_conn_latency = 0;\n            ble_conn_timeout = 0;'),
])


# --- 2026-11-16: HCI イベント履歴リング (膠着時に直近 64 件を吐く) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile uint32_t health_hci_events = 0;\nstatic uint64_t next_rssi_read_us = 0;',
     'static volatile uint32_t health_hci_events = 0;\nstatic uint64_t next_rssi_read_us = 0;\n\n// 【2026-11-16】HCI イベントの履歴 (直近 64 件)。\n// 膠着時にまとめて吐くと「沈黙が徐々に始まったか突然か」が分かる\n#define HCI_EV_RING 64\nstatic uint8_t hci_ev_code[HCI_EV_RING];\nstatic uint16_t hci_ev_gap_ms[HCI_EV_RING];\nstatic volatile uint8_t hci_ev_head = 0; // 次に書く位置\nstatic volatile uint8_t hci_ev_num = 0;  // 有効件数\nstatic void hci_dump_ev_ring(void);      // 膠着時に履歴を吐く (定義は後方)'),
    ('    if (event < 0x60) {\n        health_last_hci_us = time_us_64();\n        health_hci_events++;\n        health_last_hci_event = event;\n    }',
     '    if (event < 0x60) {\n        const uint64_t now_ev = time_us_64();\n        uint32_t ev_gap = 0;\n        if (health_last_hci_us != 0) {\n            ev_gap = (uint32_t) ((now_ev - health_last_hci_us) / 1000ULL);\n            if (ev_gap > 30000u) ev_gap = 30000u; // 30 秒で飽和\n        }\n        hci_ev_code[hci_ev_head] = event;\n        hci_ev_gap_ms[hci_ev_head] = (uint16_t) ev_gap;\n        hci_ev_head = (uint8_t) ((hci_ev_head + 1) % HCI_EV_RING);\n        if (hci_ev_num < HCI_EV_RING) hci_ev_num++;\n        health_last_hci_us = now_ev;\n        health_hci_events++;\n        health_last_hci_event = event;\n    }'),
    ('static void packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {',
     '// 【2026-11-16】HCI イベント履歴を 8 件/行で吐く。\n// 形式: "HCI-EV0 0E:12 13:15 ..." = イベントコード:直前からの経過 ms\nstatic void hci_dump_ev_ring(void) {\n    if (hci_ev_num == 0) {\n        remote_log_eventf("HCI-EV none");\n        return;\n    }\n    uint8_t n = hci_ev_num;\n    uint8_t start = (uint8_t) ((hci_ev_head + HCI_EV_RING - n) % HCI_EV_RING);\n    char buf[96];\n    for (uint8_t i = 0; i < n; i = (uint8_t) (i + 8)) {\n        int len = 0;\n        buf[0] = \'\\0\';\n        for (uint8_t j = i; j < n && j < (uint8_t) (i + 8); j++) {\n            uint8_t k = (uint8_t) ((start + j) % HCI_EV_RING);\n            int w = snprintf(buf + len, sizeof(buf) - (size_t) len, "%02X:%u ",\n                             (unsigned) hci_ev_code[k], (unsigned) hci_ev_gap_ms[k]);\n            if (w <= 0 || (len + w) >= (int) sizeof(buf)) break;\n            len += w;\n        }\n        remote_log_eventf("HCI-EV%u %s", (unsigned) i, buf);\n    }\n}\n\nstatic void packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {'),
    ('                              // 【2026-11-15】BLE 側 RSSI と最後の実 HCI イベント\n                              (int) health_ble_rssi, (unsigned) health_last_hci_event);',
     '                              // 【2026-11-15】BLE 側 RSSI と最後の実 HCI イベント\n                              (int) health_ble_rssi, (unsigned) health_last_hci_event);\n            // 【2026-11-16】沈黙の入り口を見るため、直近 64 件を吐く\n            hci_dump_ev_ring();'),
    ('        printf("[BT] Slot %d is unbonded and not in pairing mode. Radio OFF (silent).\\r\\n", current_slot + 1);',
     '        printf("[BT] Slot %d is unbonded and not in pairing mode. Radio OFF (silent).\\r\\n", current_slot + 1);\n        // 【2026-11-16】この経路だけ UDP ログに残らず、後から追えなかった\n        remote_log_eventf("BT RADIO-OFF slot=%d unbonded", current_slot + 1);'),
])


# --- 2026-11-16: CP 到着間隔 (LL 再送の指標) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static void hci_dump_ev_ring(void);      // 膠着時に履歴を吐く (定義は後方)',
     'static void hci_dump_ev_ring(void);      // 膠着時に履歴を吐く (定義は後方)\n\n// 【2026-11-16】Completed Packets (0x13) の到着間隔の統計。\n// LL 再送が起きると「パケット完了」の間隔が伸びる (正常 29-30ms)。\n// RSSI では見えない瞬間的な衝突・再送を、これで連続観測する\nstatic volatile uint32_t cp_gap_max_ms = 0;\nstatic volatile uint32_t cp_gap_slow = 0;\nstatic volatile uint32_t cp_gap_last_ms = 0;\nstatic volatile uint64_t cp_gap_prev_us = 0;\n// 【2026-11-16】CP 間隔の統計を区切る (HB ウィンドウの先頭で呼ぶ)\nvoid ble_hid_reset_cp_gap(void) {\n    cp_gap_max_ms = 0;\n    cp_gap_slow = 0;\n}'),
    ('            health_cp_events++;\n            health_cp_packets += total;\n            health_last_cp_us = time_us_64();\n            break;',
     '            health_cp_events++;\n            health_cp_packets += total;\n            {\n                // 【2026-11-16】パケット完了の間隔 = 無線が前に進んだ間隔。\n                // 正常 29-30ms (接続間隔 15ms の 2 倍)。LL 再送・衝突・\n                // ホッピング失敗がここに現れる\n                uint64_t now_cp = time_us_64();\n                if (cp_gap_prev_us != 0) {\n                    uint32_t gp = (uint32_t) ((now_cp - cp_gap_prev_us) / 1000ULL);\n                    cp_gap_last_ms = gp;\n                    if (gp > cp_gap_max_ms) cp_gap_max_ms = gp;\n                    if (gp >= 60u && cp_gap_slow < 0xFFFF) cp_gap_slow++;\n                }\n                cp_gap_prev_us = now_cp;\n            }\n            health_last_cp_us = time_us_64();\n            break;'),
    ('    out->hci_events = health_hci_events;',
     '    out->hci_events = health_hci_events;\n    out->cp_gap_max_ms = cp_gap_max_ms;\n    out->cp_gap_slow = cp_gap_slow;\n    out->cp_gap_last_ms = cp_gap_last_ms;'),
])

patch(WT + '/firmware/src/ble_hid.h', [
    # 構造体の末尾に足す (hci_events の直後を狙うと、後続のコメント行を
    # 巻き込んで別のフィールドに付いてしまう)
    ("} ble_hid_health_t;",
     "    // 【2026-11-16】Completed Packets (0x13) の到着間隔。LL 再送・衝突で伸びる\n"
     "    // (正常 29-30ms = 接続間隔 15ms の 2 倍)\n"
     "    uint32_t cp_gap_max_ms;\n"
     "    uint32_t cp_gap_slow;\n"
     "    uint32_t cp_gap_last_ms;\n"
     "} ble_hid_health_t;"),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ('void ble_hid_reset_lat_max(void);',
     'void ble_hid_reset_lat_max(void);\n// 【2026-11-16】CP 到着間隔の統計を区切る (HB ウィンドウの先頭で呼ぶ)\nvoid ble_hid_reset_cp_gap(void);'),
    ('static inline bool ble_hid_can_send(void) { return false; }',
     'static inline bool ble_hid_can_send(void) { return false; }\nstatic inline void ble_hid_reset_cp_gap(void) {}\nstatic inline void ble_hid_reset_lat_max(void) {}\nstatic inline void ble_hid_reset_dmax(void) {}'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('        const uint32_t omax_ms = tx_max_ms;',
     '        // 【2026-11-16】CP 到着間隔 (LL 再送の指標)。区間の最大と 60ms 超の回数\n        const uint32_t cpg_max = h.cp_gap_max_ms;\n        const uint32_t cpg_slow = h.cp_gap_slow;\n        const uint32_t cpg_last = h.cp_gap_last_ms;\n        ble_hid_reset_cp_gap();\n        const uint32_t omax_ms = tx_max_ms;'),
    ('cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d ccmd=%d brssi=%d hev=0x%02X hcir=%u",',
     'cu=%u aclrun=%u cpd=%u conn=%u heap=%u temp=%d ccmd=%d brssi=%d hev=0x%02X hcir=%u cpg=%u/%u/%u",'),
    ('                              (int) h.rssi, (unsigned) h.last_hci_event,\n                              (unsigned) hcir);',
     '                              (int) h.rssi, (unsigned) h.last_hci_event,\n                              (unsigned) hcir,\n                              // 【2026-11-16】CP 間隔 最大/60ms超の回数/直近\n                              (unsigned) cpg_max, (unsigned) cpg_slow, (unsigned) cpg_last);'),
])


# --- 2026-11-16: RSSI の区間最小/最大 (フェージングと実質劣化の区別) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static volatile int8_t health_ble_rssi = 127; // 127 = 未取得',
     'static volatile int8_t health_ble_rssi = 127; // 127 = 未取得\n// 【2026-11-16】RSSI は「その瞬間に受けた 1 パケット」の値なので、単発では\n// フェージングで -90 まで落ちる。HB 区間の最大/最小を持って幅を見る\nstatic volatile int8_t health_rssi_min = 127;\nstatic volatile int8_t health_rssi_max = -127;'),
    ('        case GAP_EVENT_RSSI_MEASUREMENT: {\n            health_ble_rssi = (int8_t) gap_event_rssi_measurement_get_rssi(packet);\n            break;\n        }',
     '        case GAP_EVENT_RSSI_MEASUREMENT: {\n            int8_t v = (int8_t) gap_event_rssi_measurement_get_rssi(packet);\n            health_ble_rssi = v;\n            // 【2026-11-16】区間の最小/最大を更新 (0 は無効値なので除外)\n            if (v != 0 && v < 0) {\n                if (v < health_rssi_min) health_rssi_min = v;\n                if (v > health_rssi_max) health_rssi_max = v;\n            }\n            break;\n        }'),
    ('void ble_hid_reset_cp_gap(void) {\n    cp_gap_max_ms = 0;\n    cp_gap_slow = 0;\n}',
     'void ble_hid_reset_cp_gap(void) {\n    cp_gap_max_ms = 0;\n    cp_gap_slow = 0;\n}\n// 【2026-11-16】RSSI の区間最小/最大を区切る (HB ウィンドウの先頭で呼ぶ)\nvoid ble_hid_reset_rssi_range(void) {\n    health_rssi_min = 127;\n    health_rssi_max = -127;\n}'),
    ('    out->cp_gap_last_ms = cp_gap_last_ms;',
     '    out->cp_gap_last_ms = cp_gap_last_ms;\n    out->rssi_min = health_rssi_min;\n    out->rssi_max = health_rssi_max;'),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ('} ble_hid_health_t;',
     '    // 【2026-11-16】RSSI の区間最小/最大 (dBm)。1 点の値はフェージングで\n    // -90 まで落ちるため、幅を持って区別する。127/-127 = 未取得\n    int8_t rssi_min;\n    int8_t rssi_max;\n} ble_hid_health_t;'),
    ('void ble_hid_reset_cp_gap(void);',
     'void ble_hid_reset_cp_gap(void);\n// 【2026-11-16】RSSI の区間最小/最大を区切る (HB ウィンドウの先頭で呼ぶ)\nvoid ble_hid_reset_rssi_range(void);'),
    ('static inline void ble_hid_reset_cp_gap(void) {}',
     'static inline void ble_hid_reset_cp_gap(void) {}\nstatic inline void ble_hid_reset_rssi_range(void) {}'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('        ble_hid_reset_cp_gap();\n        const uint32_t omax_ms = tx_max_ms;',
     '        ble_hid_reset_cp_gap();\n        // 【2026-11-16】RSSI の区間最小/最大 (単発値はフェージングで暴れる)\n        const int brssi_min = (int) h.rssi_min;\n        const int brssi_max = (int) h.rssi_max;\n        ble_hid_reset_rssi_range();\n        const uint32_t omax_ms = tx_max_ms;'),
    ('brssi=%d hev=0x%02X hcir=%u cpg=%u/%u/%u",',
     'brssi=%d/%d/%d hev=0x%02X hcir=%u cpg=%u/%u/%u",'),
    ('                              (int) h.rssi, (unsigned) h.last_hci_event,',
     '                              (int) h.rssi, brssi_min, brssi_max,\n                              (unsigned) h.last_hci_event,'),
])


# --- 2026-11-16: Flash 書き込みを「変わったときだけ」に (無駄な停止の削除) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static uint8_t slot_bonded_mask = 0;\nstatic slot_peer_t slot_peers[MAX_SLOTS];',
     'static uint8_t slot_bonded_mask = 0;\nstatic slot_peer_t slot_peers[MAX_SLOTS];\n// 【2026-11-16】Flash に書いた値のキャッシュ。接続のたびに無条件で 2 回書き込んで\n// いたが、ボンド情報は接続では変わらないので中身が同じなら書かない。\n// 実測: 接続 21 回で書き込み 42 回 (うち 1 回 63ms)\nstatic uint8_t saved_bonded_mask_cache = 0xFF;\nstatic slot_peer_t saved_slot_peers_cache[MAX_SLOTS];\nstatic bool saved_slot_peers_valid = false;'),
    ('static void save_slot_bonded_mask(uint8_t mask) {\n    slot_bonded_mask = mask;\n    if (!tlv_impl) return;\n    tlv_store_timed(TLV_TAG_SLOT_BOND_MASK, &mask, sizeof(mask), "mask");\n}',
     'static void save_slot_bonded_mask(uint8_t mask) {\n    slot_bonded_mask = mask;\n    if (!tlv_impl) return;\n    // 【2026-11-16】前回書いた値と同じなら書かない (Flash 停止を避ける)\n    if (saved_bonded_mask_cache == mask) return;\n    tlv_store_timed(TLV_TAG_SLOT_BOND_MASK, &mask, sizeof(mask), "mask");\n    saved_bonded_mask_cache = mask;\n}'),
    ('static void save_slot_peers(void) {\n    if (!tlv_impl) return;\n    tlv_store_timed(TLV_TAG_SLOT_PEERS, slot_peers, sizeof(slot_peers), "peers");\n}',
     'static void save_slot_peers(void) {\n    if (!tlv_impl) return;\n    // 【2026-11-16】前回書いた内容と同じなら書かない。\n    // 接続のたびに無条件で書いていた (接続 21 回で 42 回、最大 63ms) のを止める\n    if (saved_slot_peers_valid &&\n        memcmp(saved_slot_peers_cache, slot_peers, sizeof(slot_peers)) == 0) {\n        return;\n    }\n    tlv_store_timed(TLV_TAG_SLOT_PEERS, slot_peers, sizeof(slot_peers), "peers");\n    memcpy(saved_slot_peers_cache, slot_peers, sizeof(slot_peers));\n    saved_slot_peers_valid = true;\n}'),
    ('    load_slot_peers();\n    load_slot_salts();\n    load_slot_os();',
     '    load_slot_peers();\n    // 【2026-11-16】読み込んだ内容を「書き込み済み」として記憶しておく。\n    // こうしないと起動後の初回接続で必ず 1 回書いてしまう (中身は変わっていない)\n    if (tlv_impl) {\n        memcpy(saved_slot_peers_cache, slot_peers, sizeof(slot_peers));\n        saved_slot_peers_valid = true;\n    }\n    load_slot_salts();\n    load_slot_os();'),
    ('    if (len == sizeof(saved_mask)) {\n        slot_bonded_mask = saved_mask;\n    } else {\n        slot_bonded_mask = 0;\n    }',
     '    if (len == sizeof(saved_mask)) {\n        slot_bonded_mask = saved_mask;\n    } else {\n        slot_bonded_mask = 0;\n    }\n    // 【2026-11-16】読み込んだ値をキャッシュに入れる (初回接続での無駄な書き込み防止)\n    if (len == sizeof(saved_mask)) {\n        saved_bonded_mask_cache = saved_mask;\n    }'),
])


# --- 2026-11-16: リセット理由の記録 (POR / RUN / PSM / watchdog) ---
patch(WT + '/firmware/src/remote_log.cc', [
    ('#include <hardware/sync/spin_lock.h>',
     '#include <hardware/sync/spin_lock.h>\n// 【2026-11-16】リセット理由の記録用 (vreg_and_chip_reset_hw->chip_reset)\n#include <hardware/structs/vreg_and_chip_reset.h>\n#include <hardware/watchdog.h>'),
    ('    // どのビルドが焼かれているかを最初に残す (焼き間違いの検出用)\n    remote_log_eventf("BUILD %s %s", REMAPPER_BUILD_TIME, REMAPPER_GIT_SHA);',
     '    // どのビルドが焼かれているかを最初に残す (焼き間違いの検出用)\n    remote_log_eventf("BUILD %s %s", REMAPPER_BUILD_TIME, REMAPPER_GIT_SHA);\n    // 【2026-11-16】前回のリセット理由を残す。「ハングして勝手に再起動する」\n    // 現象で、電源断 (POR/BOR) か RUN ピンかウォッチドッグかを確定させるため。\n    // chip_reset のビットは「読むとクリア」されるので起動直後に 1 回だけ読む\n    {\n        const uint32_t cr = vreg_and_chip_reset_hw->chip_reset;\n        const bool por = (cr & VREG_AND_CHIP_RESET_CHIP_RESET_HAD_POR_BITS) != 0;\n        const bool run = (cr & VREG_AND_CHIP_RESET_CHIP_RESET_HAD_RUN_BITS) != 0;\n        const bool psm = (cr & VREG_AND_CHIP_RESET_CHIP_RESET_HAD_PSM_RESTART_BITS) != 0;\n        remote_log_eventf("RESET por=%u run=%u psm=%u wdg=%u raw=0x%06X",\n                          por ? 1u : 0u, run ? 1u : 0u, psm ? 1u : 0u,\n                          watchdog_caused_reboot() ? 1u : 0u, (unsigned) (cr & 0xFFFFFFu));\n    }'),
])


# --- 2026-11-20: 接続直後の無条件パラメータ要求の廃止 + reconn 計測 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('            health_acl_run = 0;\n            health_conn_count++;',
     '            health_acl_run = 0;\n            health_conn_count++;\n            // 【2026-11-20】直近 60 秒の接続成立回数 (再接続ループの検出用)\n            {\n                static uint64_t reconn_win_us = 0;\n                static uint8_t reconn_in_win = 0;\n                if (reconn_win_us == 0 || (now_us - reconn_win_us) >= 60000000ULL) {\n                    reconn_win_us = now_us;\n                    reconn_in_win = 0;\n                }\n                if (reconn_in_win < 0xFF) reconn_in_win++;\n                health_reconn_60s = reconn_in_win;\n            }'),
    ('static volatile uint32_t health_conn_count = 0;',
     'static volatile uint32_t health_conn_count = 0;\n// 【2026-11-20】直近 60 秒の接続成立回数 (再接続ループの検出用)\nstatic volatile uint8_t health_reconn_60s = 0;'),
    ('    out->conn_count = health_conn_count;',
     '    out->conn_count = health_conn_count;\n    out->reconn_60s = health_reconn_60s;'),
    ('        // 【極めて重要】接続安定化・暗号化完了直後に低遅延パラメータ（7.5ms〜11.25ms）を要求\n        // これがないとホスト（macOS/Win/Android）は 30ms〜50ms の省電力低速インターバルで動作し、\n        // 1秒間に20〜30パケットしか通らなくなるため、マウスが激しく飛び飛び（カクつき・遅延累積）になる。\n        gap_request_connection_parameter_update(con_handle, 9, 12, 0, 400);',
     '        // 【2026-11-20】接続直後の無条件パラメータ要求を廃止した。\n        // 元は「低遅延パラメータ (7.5〜11.25ms) を引き出す」目的だったが、実測では\n        // 常に ci=12 に落ち着いており効果が無かった。一方で再接続ループ (実測: 68 秒間に\n        // 6 回接続) のたびに HCI コマンドを消費し、BT PARAM が 15 秒間に 11 回、\n        // 最終的に ccmd=0 (クレジット枯渇) に至っていた。30 秒周期の PARAM-REQ\n        // (wake75) と役割が重複しているため削除する。\n        // 削除の確認用に、ここへ到達したことだけ残す (焼いた後 0 件なら削除成功)\n        remote_log_eventf("BT PARAM-ONCONNECT ci=9 lat=0 to=4000");'),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ('    uint32_t conn_count;',
     '    uint32_t conn_count;\n    // 【2026-11-20】直近 60 秒の接続成立回数。2 以上なら再接続ループ\n    uint8_t reconn_60s;'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('brssi=%d/%d/%d hev=0x%02X hcir=%u cpg=%u/%u/%u",',
     'brssi=%d/%d/%d hev=0x%02X hcir=%u cpg=%u/%u/%u reconn=%u",'),
    ('                              (unsigned) cpg_max, (unsigned) cpg_slow, (unsigned) cpg_last);',
     '                              (unsigned) cpg_max, (unsigned) cpg_slow, (unsigned) cpg_last,\n                              // 【2026-11-20】直近 60 秒の接続回数 (2 以上で再接続ループ)\n                              (unsigned) h.reconn_60s);'),
])


# --- 2026-11-20: 連続切断のバックオフ (DISC-08 連鎖の遮断) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('// 【2026-11-20】直近 60 秒の接続成立回数 (再接続ループの検出用)\nstatic volatile uint8_t health_reconn_60s = 0;',
     '// 【2026-11-20】直近 60 秒の接続成立回数 (再接続ループの検出用)\nstatic volatile uint8_t health_reconn_60s = 0;\n\n// 【2026-11-20】連続切断のバックオフ。\n// 実測: DISC-08 の直後 60 秒に 40% の確率で膠着 (CANSEND-TO) する。\n// 「1 回切れたら連鎖する」ため、短時間に連続で切れたら再接続を遅らせる\nstatic uint8_t consecutive_disc_count = 0;\nstatic uint64_t last_disc_us = 0;\n#ifndef BLE_BACKOFF_FIRST_MS\n#define BLE_BACKOFF_FIRST_MS 2000\n#endif\n#ifndef BLE_BACKOFF_SECOND_MS\n#define BLE_BACKOFF_SECOND_MS 5000\n#endif\n#ifndef BLE_BACKOFF_STABLE_MS\n#define BLE_BACKOFF_STABLE_MS 60000\n#endif'),
    ('                } else if (current_state != BLE_STATE_STANDBY_SILENT) {\n                    schedule_slot_transition(current_slot, is_pairing_mode);\n                } else {',
     '                } else if (current_state != BLE_STATE_STANDBY_SILENT) {\n                    // 【2026-11-20】連続切断のバックオフ。\n                    // DISC-08 の直後 60 秒は 40% の確率で膠着する実測があるため、\n                    // 短時間に連続で切れたら再接続を遅らせる\n                    uint64_t now_bo = time_us_64();\n                    if (last_disc_us != 0 &&\n                        (now_bo - last_disc_us) > ((uint64_t) BLE_BACKOFF_STABLE_MS * 1000ULL)) {\n                        consecutive_disc_count = 0; // 十分安定していた\n                    }\n                    last_disc_us = now_bo;\n                    if (consecutive_disc_count < 0xFF) consecutive_disc_count++;\n\n                    uint32_t backoff_ms = 0;\n                    if (consecutive_disc_count >= 3) {\n                        backoff_ms = BLE_BACKOFF_SECOND_MS;\n                    } else if (consecutive_disc_count == 2) {\n                        backoff_ms = BLE_BACKOFF_FIRST_MS;\n                    }\n                    if (backoff_ms > 0) {\n                        remote_log_eventf("BT BACKOFF n=%u ms=%u",\n                                          (unsigned) consecutive_disc_count,\n                                          (unsigned) backoff_ms);\n                        btstack_run_loop_remove_timer(&slot_transition_timer);\n                        slot_transition_target = current_slot;\n                        slot_transition_pairing = is_pairing_mode;\n                        btstack_run_loop_set_timer_handler(&slot_transition_timer, slot_transition_timer_handler);\n                        btstack_run_loop_set_timer(&slot_transition_timer, backoff_ms);\n                        btstack_run_loop_add_timer(&slot_transition_timer);\n                        adv_enable_pending = false;\n                    } else {\n                        schedule_slot_transition(current_slot, is_pairing_mode);\n                    }\n                } else {'),
    ('    out->reconn_60s = health_reconn_60s;',
     '    out->reconn_60s = health_reconn_60s;\n    out->backoff_n = consecutive_disc_count;'),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ('    uint8_t reconn_60s;',
     '    uint8_t reconn_60s;\n    // 【2026-11-20】連続切断の回数。2 以上でバックオフが入っている\n    uint8_t backoff_n;'),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ('cpg=%u/%u/%u reconn=%u",',
     'cpg=%u/%u/%u reconn=%u bof=%u",'),
    ('                              (unsigned) h.reconn_60s);',
     '                              (unsigned) h.reconn_60s,\n                              // 【2026-11-20】連続切断回数 (2 以上でバックオフ中)\n                              (unsigned) h.backoff_n);'),
])


# --- 2026-11-20: 切替後の広告遅延 (800ms) + 再接続タイムアウト延長 (60s) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('// 【BL-32】切断完了後の CYW43 内部リソース解放猶予タイマ（150ms）\n// 切断直後に連続して HCI コマンド（アドレス変更・広告開始）を投げると\n// コントローラ側でドロップして電波不発となる問題を確実に防止する',
     '// 【BL-32】切断完了後の CYW43 内部リソース解放猶予タイマ\n// 【2026-11-20】150ms → 800ms に延長。実測で切替後 479ms でホストが接続し、\n// その 2.8 秒後に rs=0x22 (LMP 応答タイムアウト) で落ちた。ホスト側ドライバの\n// 準備が整う前に接続させるとリンク層で崩れるため、広告を出すのを遅らせる\n#ifndef BLE_SLOT_MARGIN_MS\n#define BLE_SLOT_MARGIN_MS 800\n#endif\n// 【2026-11-20】再接続タイムアウト (電波 OFF までの猶予)。rs=0x22 の後は\n// ホスト側の BT スタックが復帰するまで 30 秒以上かかる\n// (実測: 0x22 → 30 秒間接続要求が来ず、RECONN-TO で電波を切った直後に復帰)\n#ifndef BLE_RECONN_TIMEOUT_MS\n#define BLE_RECONN_TIMEOUT_MS 60000\n#endif'),
    ('    btstack_run_loop_set_timer(&slot_transition_timer, 150);',
     '    btstack_run_loop_set_timer(&slot_transition_timer, BLE_SLOT_MARGIN_MS);'),
    ('        printf("[BT] Slot transition margin (150ms) complete -> apply_slot_identity(Slot %d, pairing=%d)\\r\\n",',
     '        printf("[BT] Slot transition margin (%dms) complete -> apply_slot_identity(Slot %d, pairing=%d)\\r\\n",\n               (int) BLE_SLOT_MARGIN_MS,'),
    ('    printf("[BT] Starting 150ms slot transition margin: Slot %d (pairing=%d)\\r\\n", slot + 1, is_pairing);',
     '    printf("[BT] Starting %dms slot transition margin: Slot %d (pairing=%d)\\r\\n",\n           (int) BLE_SLOT_MARGIN_MS, slot + 1, is_pairing);'),
    ('    remote_log_eventf("SLOT-MARGIN slot=%d pair=%d", slot + 1, is_pairing);',
     '    remote_log_eventf("SLOT-MARGIN slot=%d pair=%d ms=%u", slot + 1, is_pairing,\n                      (unsigned) BLE_SLOT_MARGIN_MS);'),
])


# --- 2026-11-20: 再接続カウントダウンも BLE_RECONN_TIMEOUT_MS に追随させる ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('            int rem = 30 - (int)((now_us - reconnect_start_us) / 1000000);',
     '            int rem = (int) (BLE_RECONN_TIMEOUT_MS / 1000) - \n                      (int) ((now_us - reconnect_start_us) / 1000000);'),
])


# --- 2026-11-20: 切替中は広告を張り直さない (前スロットの接続を防ぐ) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('    btstack_run_loop_remove_timer(&slot_transition_timer);\n    btstack_run_loop_set_timer_handler(&slot_transition_timer, slot_transition_timer_handler);\n    btstack_run_loop_set_timer(&slot_transition_timer, BLE_SLOT_MARGIN_MS);\n    btstack_run_loop_add_timer(&slot_transition_timer);\n}',
     '    // 【2026-11-20】待つ前に広告を確実に止める。800ms 待つあいだ前のスロットの\n    // 広告が生きていると、そちらのホストが接続してしまい\n    // 「切り替えたのに前のスロットで動く」状態になる。\n    // 呼び出し元は main ループ (ロック非保持) と切断ハンドラ (async, 保持) の\n    // 両方があるため、ここで明示的にロックを取る\n    ble_lock();\n    adv_enable_pending = false;\n    adv_set(0);\n    ble_unlock();\n    btstack_run_loop_remove_timer(&slot_transition_timer);\n    btstack_run_loop_set_timer_handler(&slot_transition_timer, slot_transition_timer_handler);\n    btstack_run_loop_set_timer(&slot_transition_timer, BLE_SLOT_MARGIN_MS);\n    btstack_run_loop_add_timer(&slot_transition_timer);\n}'),
])


# --- 2026-11-20 (wake85): 切替中は広告を出さない (前スロットへの接続を防ぐ) ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('static void adv_set(int enable) {\n    adv_enable_req = enable;',
     '// 【2026-11-20】スロット切替の待機中フラグ。adv_set より前に宣言する必要がある\nstatic volatile bool slot_adv_block = false;\n\nstatic void adv_set(int enable) {\n    // 【2026-11-20】スロット切替の待機中は広告を出さない。ここを開けておくと、\n    // 切断ハンドラ・ADV-RETRY・kick など別経路の「広告を出し直す」要求が割り込み、\n    // 前スロットの広告が復活してそちらのホストに繋がれる\n    // (実測: 切替直後に Mac が slot=1 へ接続し slot1 として動いた)\n    if (enable && slot_adv_block) {\n        remote_log_eventf("SLOT-ADV-BLOCK st=%d", (int) current_state);\n        adv_enable_req = 0;\n        return;\n    }\n    adv_enable_req = enable;'),
    ('        remote_log_eventf("SLOT-APPLY slot=%d pair=%d", slot + 1, is_pairing_mode);\n        apply_slot_identity(slot);',
     '        remote_log_eventf("SLOT-APPLY slot=%d pair=%d", slot + 1, is_pairing_mode);\n        slot_adv_block = false; // 待機終了 = 以降の広告要求は通す\n        apply_slot_identity(slot);'),
    ('    ble_lock();\n    adv_enable_pending = false;\n    adv_set(0);\n    ble_unlock();\n    btstack_run_loop_remove_timer(&slot_transition_timer);',
     '    ble_lock();\n    slot_adv_block = true; // 待機終了までは広告を出さない\n    adv_enable_pending = false;\n    adv_set(0);\n    ble_unlock();\n    btstack_run_loop_remove_timer(&slot_transition_timer);'),
    ('    btstack_run_loop_remove_timer(&slot_transition_timer);\n    btstack_run_loop_remove_timer(&bl17_cooldown_timer);\n    bl17_reject_in_progress = false;\n    printf("[BT] Request Pairing Mode for Slot %d\\r\\n", slot + 1);',
     '    btstack_run_loop_remove_timer(&slot_transition_timer);\n    // 待機中の切替は取り消されるので、広告ブロックも解除する\n    slot_adv_block = false;\n    slot_transition_target = -1;\n    btstack_run_loop_remove_timer(&bl17_cooldown_timer);\n    bl17_reject_in_progress = false;\n    printf("[BT] Request Pairing Mode for Slot %d\\r\\n", slot + 1);'),
    ('                        btstack_run_loop_add_timer(&slot_transition_timer);\n                        adv_enable_pending = false;',
     '                        btstack_run_loop_add_timer(&slot_transition_timer);\n                        adv_enable_pending = false;\n                        // 切替待機のブロックは解除する (このタイマは広告再開用)\n                        slot_adv_block = false;'),
    ('    // 復帰用タイマ/遷移タイマを停止\n    btstack_run_loop_remove_timer(&slot_transition_timer);',
     '    // 復帰用タイマ/遷移タイマを停止 (切替待機のブロックも解除しておく)\n    slot_adv_block = false;\n    btstack_run_loop_remove_timer(&slot_transition_timer);'),
])


# --- 2026-11-22 (wake86): adv_set の応答待ちタイマを実遷移時だけ立てる ---
# 19:45 の誤検出 (ADV-EN 成功の 3 秒後に HCI-RECYCLE → AUTO-REBOOT) の原因。
# apply_slot_identity は +200ms 後に adv_set(1) を予約するが、BTstack は
# 内部状態が ACTIVE だと**コマンドを送らない** (hci.c:6976)。それでも毎回
# タイマを立て直すと「送っていないのに応答待ち」になり DEAD と誤判定する。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""    adv_enable_req = enable;
    // 【2026-11-12】enable 要求から ADV-EN 完了までの経過を測る
    if (enable) {
        adv_pending_since_us = time_us_64();
    } else {
        adv_pending_since_us = 0;
    }""",
     """    // 【2026-11-22】タイマは「0→1 の実遷移」だけで立てる。
    // すでに enable 要求中の状態で adv_set(1) を呼び直しても、BTstack は
    // 内部状態が ACTIVE なら**コマンドを送らない** (hci.c:6976)。それなのに
    // 毎回タイマを立て直すと「送っていないのに応答待ち」になり、
    // 3 秒後に DEAD と誤判定する (19:45 実測: ADV-EN 成功直後に HCI-RECYCLE。
    //  ADV-EN 36.311 → 遅延有効化 36.33 → 39.29 で HCI-RECYCLE)
    const bool was_enable_req = (adv_enable_req != 0);
    adv_enable_req = enable;
    if (enable) {
        if (!was_enable_req || adv_force_rearm) {
            adv_pending_since_us = time_us_64();
        }
    } else {
        adv_pending_since_us = 0;
    }
    adv_force_rearm = false;"""),
    ("""static volatile int adv_enable_req = 0;""",
     """static volatile int adv_enable_req = 0;
// 【2026-11-22】素の gap_advertisements_enable(0) を挟んで広告を張り直す経路で、
// adv_set(1) の応答待ちタイマを確実に再武装させるための 1 回限りフラグ
static volatile bool adv_force_rearm = false;"""),
    ("""                adv_pending_since_us = now_d;
                gap_advertisements_enable(0);
                adv_set(1);""",
     """                adv_pending_since_us = now_d;
                gap_advertisements_enable(0);
                adv_force_rearm = true; // 素の disable を挟んだので再武装する
                adv_set(1);"""),
    ("""            adv_verify_deadline_us = now_us + 1500000ULL;
            gap_advertisements_enable(0);
            adv_set(1);""",
     """            adv_verify_deadline_us = now_us + 1500000ULL;
            gap_advertisements_enable(0);
            adv_force_rearm = true; // 素の disable を挟んだので再武装する
            adv_set(1);"""),
])


# --- 2026-11-22 (wake87): クレジット消費の内訳計装 ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ('        case HCI_EVENT_COMMAND_COMPLETE: {\n            uint16_t opcode = hci_event_command_complete_get_command_opcode(packet);\n            const uint8_t* params = hci_event_command_complete_get_return_parameters(packet);',
     '        case HCI_EVENT_COMMAND_STATUS: {\n            // 【2026-11-22】Command Status は「受理したが完了は後で」の応答。\n            // packet[3] (num_hci_command_packets) が 0 だとクレジットが戻らない\n            uint8_t st_status = hci_event_command_status_get_status(packet);\n            uint8_t st_credits = hci_event_command_status_get_num_hci_command_packets(packet);\n            uint16_t st_opcode = hci_event_command_status_get_command_opcode(packet);\n            if (st_credits == 0) {\n                remote_log_eventf("BT CMDSTATUS-NOCRED status=0x%02X op=0x%04X",\n                                  st_status, (unsigned) st_opcode);\n                cmdstatus_nocredit++;\n            }\n            break;\n        }\n\n        case HCI_EVENT_COMMAND_COMPLETE: {\n            uint16_t opcode = hci_event_command_complete_get_command_opcode(packet);\n            const uint8_t* params = hci_event_command_complete_get_return_parameters(packet);\n            // 【2026-11-22】どのコマンドがクレジットを消費しているかを特定する。\n            // 膠着時に ccmd=0 になるが、その直前の HB では ccmd=1 だった\n            // (実測 10:22:07 ccmd=1 → 10:22:08 ccmd=0)。つまり「枯渇」ではなく\n            // 「1 個しかないクレジットを誰かが掴んだまま」の状態\n            {\n                uint8_t ogf = (uint8_t) (opcode >> 10);\n                uint8_t ocf = (uint8_t) (opcode & 0x3FF);\n                if (ogf == 0x08) {\n                    if (ocf == 0x0A) hci_cmd_le_set_adv_enable++;\n                    else if (ocf == 0x06) hci_cmd_le_set_adv_params++;\n                    else if (ocf == 0x05) hci_cmd_le_set_random_addr++;\n                    else if (ocf == 0x13) hci_cmd_le_conn_update++;\n                    else hci_cmd_le_other++;\n                } else if (ogf == 0x05) {\n                    // RSSI \u53d6\u5f97\u306f LE \u3067\u306f\u306a\u304f Status Parameters (OGF 0x05 / OCF 0x05)\n                    if (ocf == 0x05) hci_cmd_read_rssi++;\n                    else hci_cmd_other++;\n                } else if (ogf == 0x01) {\n                    hci_cmd_link_control++;\n                } else if (ogf == 0x03) {\n                    hci_cmd_ctrl_baseband++;\n                } else {\n                    hci_cmd_other++;\n                }\n            }'),
    ('static volatile uint32_t health_hci_events = 0;',
     'static volatile uint32_t health_hci_events = 0;\n// 【2026-11-22】HCI コマンドのオペコード別カウント (クレジット消費の内訳)\nstatic volatile uint16_t hci_cmd_le_set_adv_enable = 0;\nstatic volatile uint16_t hci_cmd_le_set_adv_params = 0;\nstatic volatile uint16_t hci_cmd_le_set_random_addr = 0;\nstatic volatile uint16_t hci_cmd_le_conn_update = 0;\nstatic volatile uint16_t hci_cmd_le_other = 0;\nstatic volatile uint16_t hci_cmd_link_control = 0;\nstatic volatile uint16_t hci_cmd_ctrl_baseband = 0;\nstatic volatile uint16_t hci_cmd_other = 0;\n// RSSI \u53d6\u5f97 (OGF 0x05 / OCF 0x05)\u3002\u5e73\u5e38\u6642\u306e\u4e3b\u6210\u5206\u306a\u306e\u3067\u72ec\u7acb\u3057\u3066\u6570\u3048\u308b\nstatic volatile uint16_t hci_cmd_read_rssi = 0;\nstatic volatile uint16_t cmdstatus_nocredit = 0;'),
    ('            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d ccmd=%d brssi=%d hev=0x%02X",',
     '            remote_log_eventf("BT CMDCOUNT advE=%u advP=%u addr=%u connU=%u leO=%u link=%u bb=%u oth=%u nocred=%u",\n                              (unsigned) hci_cmd_le_set_adv_enable,\n                              (unsigned) hci_cmd_le_set_adv_params,\n                              (unsigned) hci_cmd_le_set_random_addr,\n                              (unsigned) hci_cmd_le_conn_update,\n                              (unsigned) hci_cmd_le_other,\n                              (unsigned) hci_cmd_link_control,\n                              (unsigned) hci_cmd_ctrl_baseband,\n                              (unsigned) hci_cmd_other,\n                              (unsigned) cmdstatus_nocredit);\n            remote_log_eventf("CANSEND-TO n=%d hci_idle=%ums cp_idle=%ums rlog_age=%ums rssi=%d conn=%u heap=%u temp=%d ccmd=%d brssi=%d hev=0x%02X",'),
])


# --- 2026-11-22 (wake88): HB に HCI コマンドレートと nocred を出す (ベースライン) ---
patch(WT + '/firmware/src/ble_hid.h', [
    ("""    // HCI イベント総数 (HB 側で差分を取り、1 秒あたりの到着数を見る)
    uint32_t hci_events;""",
     """    // HCI イベント総数 (HB 側で差分を取り、1 秒あたりの到着数を見る)
    uint32_t hci_events;
    // 【2026-11-22】HCI コマンド総数と、Command Status でクレジット 0 が返った累計。
    // 膠着時に「1 個しかないクレジットを誰が掴んだか」を確率で判断するベースライン
    uint32_t hci_cmds;
    uint32_t cmd_nocredit;"""),
    ("""    out->cp_events = 0;
    out->cp_packets = 0;
    out->disc = 0;""",
     """    out->cp_events = 0;
    out->cp_packets = 0;
    out->hci_cmds = 0;
    out->cmd_nocredit = 0;
    out->disc = 0;"""),
])


# --- 2026-11-22 (wake88): コマンド総数を health 構造体へ ---
patch(WT + '/firmware/src/ble_hid.cc', [
    ("    out->rssi = health_ble_rssi;",
     """    out->rssi = health_ble_rssi;
    out->hci_cmds = (uint32_t) hci_cmd_le_set_adv_enable + hci_cmd_le_set_adv_params +
                    hci_cmd_le_set_random_addr + hci_cmd_le_conn_update +
                    hci_cmd_le_other + hci_cmd_link_control +
                    hci_cmd_ctrl_baseband + hci_cmd_other + hci_cmd_read_rssi;
    out->cmd_nocredit = cmdstatus_nocredit;"""),
])


# --- 2026-11-22 (wake88): HB に hcmd= (区間コマンド数) と nocred= を追加 ---
patch(WT + '/firmware/src/remote_log.cc', [
    ("static uint32_t ble_hb_hci = 0;",
     """static uint32_t ble_hb_hci = 0;
// 【2026-11-22】HCI コマンド総数の前回値 (区間差分 = 平常時のコマンドレート)
static uint32_t ble_hb_cmds = 0;"""),
    ("        const uint32_t hci_delta = h.hci_events - ble_hb_hci;",
     """        const uint32_t hci_delta = h.hci_events - ble_hb_hci;
        // 【2026-11-22】区間あたりの HCI コマンド数。平常時は 5 秒で 2〜4 個程度
        const uint32_t cmd_delta = h.hci_cmds - ble_hb_cmds;
        ble_hb_cmds = h.hci_cmds;"""),
    ('hcir=%u cpg=%u/%u/%u reconn=%u bof=%u",',
     'hcir=%u cpg=%u/%u/%u reconn=%u bof=%u hcmd=%u nocred=%u",'),
    ("""                              // 【2026-11-20】連続切断回数 (2 以上でバックオフ中)
                              (unsigned) h.backoff_n);""",
     """                              // 【2026-11-20】連続切断回数 (2 以上でバックオフ中)
                              (unsigned) h.backoff_n,
                              // 【2026-11-22】区間の HCI コマンド数 / クレジット 0 応答の累計
                              (unsigned) cmd_delta,
                              (unsigned) h.cmd_nocredit);"""),
])


# --- 2026-11-22 (wake89): HB にコマンド種別の区間差分を出す ---
patch(WT + '/firmware/src/ble_hid.h', [
    ("""    uint32_t hci_cmds;
    uint32_t cmd_nocredit;""",
     """    uint32_t hci_cmds;
    uint32_t cmd_nocredit;
    // 【2026-11-22】コマンド種別の累計。HB 側で差分を取り「区間で何が増えたか」を見る。
    // 平常時は LE その他 (= RSSI 取得) が主成分。膠着時に link/connU が伸びれば
    // それが犯人 (1 個しかないクレジットを掴んだまま返していない)
    uint32_t cmd_adv_enable;
    uint32_t cmd_adv_params;
    uint32_t cmd_adv_addr;
    uint32_t cmd_conn_update;
    uint32_t cmd_le_other;
    uint32_t cmd_link_ctrl;
    uint32_t cmd_ctrl_bb;
    uint32_t cmd_other;\n    // 【2026-11-22】RSSI \u53d6\u5f97 (OGF 0x05 / OCF 0x05)\u3002\u5e73\u5e38\u6642\u306e\u4e3b\u6210\u5206\n    uint32_t cmd_read_rssi;"""),
    ("""    out->hci_cmds = 0;
    out->cmd_nocredit = 0;""",
     """    out->hci_cmds = 0;
    out->cmd_nocredit = 0;
    out->cmd_adv_enable = 0;
    out->cmd_adv_params = 0;
    out->cmd_adv_addr = 0;
    out->cmd_conn_update = 0;
    out->cmd_le_other = 0;
    out->cmd_link_ctrl = 0;
    out->cmd_ctrl_bb = 0;
    out->cmd_other = 0;\n    out->cmd_read_rssi = 0;"""),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ("    out->cmd_nocredit = cmdstatus_nocredit;",
     """    out->cmd_nocredit = cmdstatus_nocredit;
    out->cmd_adv_enable = hci_cmd_le_set_adv_enable;
    out->cmd_adv_params = hci_cmd_le_set_adv_params;
    out->cmd_adv_addr = hci_cmd_le_set_random_addr;
    out->cmd_conn_update = hci_cmd_le_conn_update;
    out->cmd_le_other = hci_cmd_le_other;
    out->cmd_link_ctrl = hci_cmd_link_control;
    out->cmd_ctrl_bb = hci_cmd_ctrl_baseband;
    out->cmd_other = hci_cmd_other;\n    out->cmd_read_rssi = hci_cmd_read_rssi;"""),
])

patch(WT + '/firmware/src/remote_log.cc', [
    ("static uint32_t ble_hb_cmds = 0;",
     """static uint32_t ble_hb_cmds = 0;
// 【2026-11-22】コマンド種別の前回値 (区間差分を HB に出す)
static uint32_t ble_hb_advE = 0, ble_hb_advP = 0, ble_hb_addr = 0, ble_hb_connU = 0;
static uint32_t ble_hb_leO = 0, ble_hb_link = 0, ble_hb_bb = 0, ble_hb_oth = 0;\nstatic uint32_t ble_hb_rssi_cmd = 0;"""),
    ("""        const uint32_t cmd_delta = h.hci_cmds - ble_hb_cmds;
        ble_hb_cmds = h.hci_cmds;""",
     """        const uint32_t cmd_delta = h.hci_cmds - ble_hb_cmds;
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
        ble_hb_oth = h.cmd_other;\n        const uint32_t d_rssi = h.cmd_read_rssi - ble_hb_rssi_cmd;\n        ble_hb_rssi_cmd = h.cmd_read_rssi;"""),
    ('hcmd=%u nocred=%u",',
     'hcmd=%u/%u/%u/%u/%u/%u/%u/%u/%u/%u nocred=%u",'),
    ("""                              (unsigned) cmd_delta,
                              (unsigned) h.cmd_nocredit);""",
     """                              // 合計/内訳: advE/advP/addr/connU/leO/link/bb/oth
                              (unsigned) cmd_delta,
                              (unsigned) d_advE, (unsigned) d_advP, (unsigned) d_addr,
                              (unsigned) d_connU, (unsigned) d_leO, (unsigned) d_link,
                              (unsigned) d_bb, (unsigned) d_oth,
                              (unsigned) d_rssi,
                              (unsigned) h.cmd_nocredit);"""),
])


# --- 2026-11-22 (wake91): 切替時に送信キューを捨てる (押しっぱなし防止) ---
# 切替直前の入力 (押下中のマウスボタン/キー) がキューに残り、切替先の
# ホストへ送られ続けて「左クリックが解除されない・キーボードが効かない」。
# 実測: 切替直前 in=357 → 切替後 in=0 なのに dmax=2 の同一レポートが 7/s。
# prev_reports も消さないと needs_to_be_sent() が誤判定して積み直し続ける。
patch(WT + '/firmware/src/remapper.cc', [
    ("""void reset_state() {
    memset(registers, 0, sizeof(registers));
    accumulated.clear();
    layer_state_mask = 1;
    frame_counter = 0;
}""",
     """void reset_state() {
    memset(registers, 0, sizeof(registers));
    accumulated.clear();
    layer_state_mask = 1;
    frame_counter = 0;
}

// 【2026-11-22】送信キューと「前回送った値」を捨てる。
// スロット切替をまたぐと、切替前の入力 (押下中のマウスボタンやキー) が
// キューに残り、新しいスロットで送られ続ける。ホスト側では「押しっぱなし」
// になり、左クリックが解除されない・キーボードが効かない症状になる。
// 切替先には RELEASE-ALL で全キー離下を送るので、捨てても押しっぱなしにならない。
// prev_reports も消す: 残すと needs_to_be_sent() が「前回と違う」と誤判定し、
// 同じレポートを永久に積み直す (実測: in=0 dmax=2 で ok が 7/s 伸び続けた)
void reset_output_queue(void) {
    or_head = 0;
    or_tail = 0;
    or_items = 0;
    memset(outgoing_reports, 0, sizeof(outgoing_reports));
    for (unsigned int i = 0; i < report_ids.size(); i++) {
        uint8_t report_id = report_ids[i];
        if (reports[report_id] != nullptr) {
            memset(reports[report_id], 0, report_sizes[report_id]);
        }
        if (prev_reports[report_id] != nullptr) {
            memset(prev_reports[report_id], 0, report_sizes[report_id]);
        }
    }
}"""),
])

patch(WT + '/firmware/src/remapper.h', [
    ("void reset_state();",
     "void reset_state();\n// 【2026-11-22】スロット切替時に送信キューと前回値を捨てる (押しっぱなし防止)\nvoid reset_output_queue(void);"),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ('#include "ble_hid.h"',
     '#include "ble_hid.h"\n#include "remapper.h" // 【2026-11-22】切替時に送信キューを捨てる'),
    ("""    ble_lock();
    slot_adv_block = true; // 待機終了までは広告を出さない
    adv_enable_pending = false;
    adv_set(0);
    ble_unlock();""",
     """    // 【2026-11-22】切替前の入力を捨てる。残すと切替先のホストに
    // 「押しっぱなし」のレポートが送られ、左クリックが解除されない・
    // キーボードが効かない症状になる (実測: 切替直前に in=357 の入力があり、
    // 切替後 in=0 なのに dmax=2 の同じレポートが 7/s で送られ続けた)。
    // 切替先では RELEASE-ALL で全キー離下を送るので押しっぱなしにはならない。
    // 注: 切断完了ハンドラ (async, ロック保持) からも呼ばれるが、
    // この関数はキュー操作だけで BTstack に触らないためロック不要
    reset_output_queue();
    ble_lock();
    slot_adv_block = true;
    adv_enable_pending = false; // 予約済みの有効化も取り消す
    adv_set(0);
    ble_unlock();"""),
])


# --- 2026-11-22 (wake92): USB 側もマウス/コンシューマの押下を離す ---
# ルディのシナリオ: slot2 -> slot1 切替中に USB ホストモードになり、その間に
# マウスを操作 → 左クリックが PC 側に残り、BLE に戻っても解除されない。
# 既存の usb_clear_kbd_report() はキーボード (report_id 2) だけだった。
patch(WT + '/firmware/src/main.cc', [
    ("""extern "C" void usb_clear_kbd_report(void) {
    uint8_t zero_kbd[16] = {0};
    if (tud_mounted() && !tud_suspended()) {
        tud_hid_n_report(0, 2, zero_kbd, sizeof(zero_kbd));
    }
}""",
     """extern "C" void usb_clear_kbd_report(void) {
    uint8_t zero_kbd[16] = {0};
    if (tud_mounted() && !tud_suspended()) {
        tud_hid_n_report(0, 2, zero_kbd, sizeof(zero_kbd));
    }
}

// 【2026-11-22】BLE へ戻るときに USB 側の押下状態も消す。
// 以前はキーボード (report_id 2) だけ消していたため、USB モード中に
// 左クリックを押すと PC 側に「押下中」が残り、BLE に戻っても解除されなかった
// (実測: 切替中に USB モードで操作 → 以後ずっと左クリックが効きっぱなし)
extern "C" void usb_clear_all_reports(void) {
    if (!tud_mounted() || tud_suspended()) return;
    uint8_t zero_kbd[16] = {0};
    uint8_t zero_mouse[8] = {0};
    uint8_t zero_consumer[4] = {0};
    tud_hid_n_report(0, 2, zero_kbd, sizeof(zero_kbd));
    tud_hid_n_report(0, 1, zero_mouse, sizeof(zero_mouse));
    tud_hid_n_report(0, 3, zero_consumer, sizeof(zero_consumer));
}"""),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ("void usb_clear_kbd_report(void);",
     "void usb_clear_kbd_report(void);\n// 【2026-11-22】BLE へ戻るときに USB 側の押下状態も消す (マウス/コンシューマ含む)\nvoid usb_clear_all_reports(void);"),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ("""static void send_all_release_reports(void) {
    usb_clear_kbd_report();""",
     """static void send_all_release_reports(void) {
    // 【2026-11-22】USB 側もキーボードだけでなくマウス/コンシューマを離す。
    // 以前はキーボードだけだったため、切替中に USB モードで押した左クリックが
    // PC 側に残り、BLE に戻っても解除されない症状が出ていた
    usb_clear_all_reports();"""),
])


# --- 2026-11-22 (wake93): ホットキーをプレフィックス方式に作り直す ---
# 旧方式 (Cmd+Ctrl+F1〜F4 の同時押し) は修飾キーを押している間ずっとホットキー
# 扱いになり、その間の入力が飲まれる。スロット切替中の「押しっぱなし」
# 「キーボードが効かない」症状の温床だった。
#
# 新方式:
#   Cmd+Ctrl+Alt を押して 800ms 以内に離す → モード成立 (OLED に "$ ")
#   コマンドを打って Enter で実行・終了 (成否に関わらず抜ける):
#     s1..s4 / p1..p4 / clear [1-4|all] / bt [status|toggle] / exit|e / quit|q
#   Esc で即抜け。5 秒無入力でタイムアウト (破棄)
#
# 【重要】キーボードレポートはビットマップ形式 (Usage 0x04-0x73 の 112 ビット)。
# Usage ID の配列として読むと e→m / k→a になり Esc/Enter が来なくなる
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""bool ble_hid_check_hotkey(uint8_t interface, const uint8_t* report_with_id, uint8_t len) {
    (void)interface;
    if (len < 9) return false;

    uint8_t report_id = report_with_id[0];
    const uint8_t* report_data = report_with_id + 1;

    // キーボードレポート（ID 2）のみ対象
    if (report_id != 2) return false;

    uint8_t modifier = report_data[0];

    // Left/Right の Ctrl (0x01 / 0x10) と Win/GUI (0x08 / 0x80) の両方が含まれているか
    bool ctrl_pressed = (modifier & 0x11) != 0; // Left/Right Ctrl
    bool gui_pressed  = (modifier & 0x88) != 0; // Left/Right GUI (Win/Cmd)
    bool alt_pressed  = (modifier & 0x44) != 0; // Left/Right Alt

    // F1 〜 F4 のスロット判定（通常数字キーやテンキーの誤判定を完全に排除）
    int slot = -1;
    // Backspace (Usage 0x2A: report_data[5] bit 6 / 0x40) または Forward Delete (Usage 0x4C: report_data[10] bit 0 / 0x01) でボンド全消去
    bool backspace_pressed = ((report_data[5] & 0x40) != 0) || ((report_data[10] & 0x01) != 0);
    if      ((report_data[7] & 0x40) != 0) slot = 0; // F1 -> Slot 1
    else if ((report_data[7] & 0x80) != 0) slot = 1; // F2 -> Slot 2
    else if ((report_data[8] & 0x01) != 0) slot = 2; // F3 -> Slot 3
    else if ((report_data[8] & 0x02) != 0) slot = 3; // F4 -> Slot 4

    static int last_pressed_slot = -1;
    static bool last_alt_pressed = false;
    static bool clear_bonds_was_pressed = false;

    // 全ボンド消去ホットキー: Ctrl + Win + Alt + Backspace / Delete
    if (ctrl_pressed && gui_pressed && alt_pressed && backspace_pressed) {
        if (!clear_bonds_was_pressed) {
            clear_bonds_was_pressed = true;
            send_all_release_reports();
            printf("[BT] *** HOTKEY: Clear All BLE Bonds ***\\r\\n");
            ble_clear_bonds();
        }
        return true;
    }
    clear_bonds_was_pressed = false;

    // ペアリングホットキー（2段階・カレントスロット専用）: Ctrl + Win + Alt + Space
    // 1回目: カレントスロットのボンドを消去 / 2回目 (消去済み): そのスロットでペアリング開始
    bool space_pressed = (report_data[6] & 0x01) != 0; // Usage 0x2C (Space)
    static bool space_was_pressed = false;
    if (ctrl_pressed && gui_pressed && alt_pressed && space_pressed) {
        if (!space_was_pressed) {
            space_was_pressed = true;
            send_all_release_reports();
            if (is_slot_bonded(current_slot)) {
                printf("[BT] *** HOTKEY: Clear bond of current slot %d ***\\r\\n", current_slot + 1);
                ble_clear_slot_bonds(current_slot);
            } else {
                printf("[BT] *** HOTKEY: Start pairing for current slot %d ***\\r\\n", current_slot + 1);
                ble_enter_pairing_mode(current_slot);
            }
        }
        return true;
    }
    space_was_pressed = false;

    // OS手動切替ホットキー: Ctrl + Win + Alt + 'O'
    // 'O' は Usage 0x12 -> report_data[2] bit 6 (0x40)
    bool o_pressed = (report_data[2] & 0x40) != 0;
    static bool o_was_pressed = false;
    if (ctrl_pressed && gui_pressed && alt_pressed && o_pressed) {
        if (!o_was_pressed) {
            o_was_pressed = true;
            send_all_release_reports();
            char cur = slot_os[current_slot];
            char next_os = 'M';
            if (cur == 'M') next_os = 'W';
            else if (cur == 'W') next_os = 'A';
            else if (cur == 'A') next_os = 'I';
            else if (cur == 'I') next_os = '-';
            else next_os = 'M';

            slot_os[current_slot] = next_os;
            oled_set_slot_os(current_slot, next_os);
            schedule_save_slot_os(); // 2秒安定後にFlashへ遅延保存（連打時のFlash摩耗・競合防止）
            char os_toast[32];
            snprintf(os_toast, sizeof(os_toast), "Slot %d OS -> %c", current_slot + 1, next_os);
            oled_show_toast(os_toast, 3000);
            printf("[BT] *** HOTKEY: Slot %d OS set to %c ***\\r\\n", current_slot + 1, next_os);
        }
        return true;
    }
    o_was_pressed = false;

    // Alt 付きの F キーはスロット操作に使わない（OS 側のショートカットへそのまま通す）
    int current_slot_request = (ctrl_pressed && gui_pressed && !alt_pressed && slot >= 0) ? slot : -1;

    if (current_slot_request >= 0) {
        if (current_slot_request != last_pressed_slot || alt_pressed != last_alt_pressed) {
            last_pressed_slot = current_slot_request;
            last_alt_pressed = alt_pressed;
            send_all_release_reports();
            printf("[BT] *** HOTKEY: Switch to slot %d ***\\r\\n", slot + 1);
            ble_switch_slot(slot);
        }
        return true; // ホットキー成立中は常に消費
    }

    // Fキーまたは修飾キーが離されたらリセット
    last_pressed_slot = -1;
    last_alt_pressed = false;
    return false;
}

""",
     """// =========================================================================
// 【2026-11-22】ホットキー: プレフィックス方式 (Cmd+Ctrl+Alt を押して離す)
//
// 旧方式 (Cmd+Ctrl+F1〜F4 の同時押し) は、修飾キーを押している間ずっと
// ホットキー扱いになり、その間の入力が飲まれる。スロット切替中に
// 「押しっぱなし」「キーが効かない」症状の温床だったため作り直した。
//
// 流れ:
//   IDLE       : Cmd+Ctrl+Alt が揃う        → PREFIX_HOLD
//   PREFIX_HOLD: 800ms 以内に3つとも離す     → ARMED (OLED に "$ ")
//              : 別キー押下 / 800ms 超過     → IDLE (そのままホストへ)
//   ARMED      : 文字キー                    → TYPING
//              : Esc / 5 秒経過              → IDLE
//   TYPING     : 文字キー (Shift 可)         → バッファへ
//              : Backspace                   → 1 文字削除
//              : Enter                       → 解析・実行
//              : Esc                         → 破棄して IDLE
//              : Ctrl/Alt/GUI                → 破棄して IDLE (事故防止)
//              : 5 秒無入力                  → 破棄して IDLE
//
// コマンド (スペースは無視、大文字小文字も区別しない):
//   s1..s4 / p1..p4 / clear [1-4|all] / bt [status|on|off] / exit|e / quit|q
// =========================================================================

#define HOTKEY_PREFIX_RELEASE_US 800000ULL   // 3つを離しきるまでの猶予
#define HOTKEY_ARMED_TIMEOUT_US  5000000ULL  // モードに入ってから打ち始めるまで
#define HOTKEY_TYPING_TIMEOUT_US 5000000ULL  // 最後の打鍵から確定まで
#define HOTKEY_BUF_MAX 24

typedef enum {
    HK_IDLE = 0,
    HK_PREFIX_HOLD,
    HK_ARMED,
    HK_TYPING,
    HK_CONSUMED, // 実行後、全キーが離れるまで消費し続ける
} hotkey_state_t;

static hotkey_state_t hk_state = HK_IDLE;
static uint64_t hk_state_us = 0;             // 状態に入った時刻
static uint64_t hk_prefix_release_us = 0;    // 離し始めの時刻 (0 = まだ揃っていない)
static char hk_buf[HOTKEY_BUF_MAX + 1];
static uint8_t hk_buf_len = 0;
// エッジ検出用: 前回の 112 ビット分のキー状態 (bitmap をそのまま保持)
static uint8_t hk_prev_keys[14];

// 修飾キーのビット
#define HK_MOD_CTRL 0x11 // Left/Right Ctrl
#define HK_MOD_GUI  0x88 // Left/Right GUI (Win/Cmd)
#define HK_MOD_ALT  0x44 // Left/Right Alt
#define HK_MOD_SHIFT 0x22 // Left/Right Shift

// 【2026-11-22】HID Usage ID → 文字。
// ホットキーの入力に必要な範囲だけ対応する (英小文字・数字・スペース・コロン・
// ハイフン・アンダースコア)。Shift の有無で変わる記号も考慮する。
// JIS 配列では ':' が独立キー (Usage 0x34) にあるため、両方を受け付ける
static char hk_keycode_to_char(uint8_t k, bool shift) {
    // 英字 (Usage 0x04-0x1D = a-z)
    if (k >= 0x04 && k <= 0x1D) {
        char c = (char) ('a' + (k - 0x04));
        return shift ? (char) (c - 'a' + 'A') : c;
    }
    // 数字 1-9 (0x1E-0x26), 0 (0x27)
    if (k >= 0x1E && k <= 0x27) {
        char c = (k == 0x27) ? '0' : (char) ('1' + (k - 0x1E));
        return c;
    }
    switch (k) {
        case 0x2C: return ' ';            // Space
        case 0x2D: return shift ? '_' : '-'; // - _
        // ';' の位置: US では Shift で ':'、JIS では Shift で '+'
        case 0x33: return shift ? ':' : ';';
        // ''' の位置: JIS では ':' が独立している (Shift 不要)。
        // US では Shift で '"'。どちらでも ':' として受け付ける
        case 0x34: return ':';
        default: return 0;
    }
}

// 【2026-11-22】このファームのキーボードレポートは「ビットマップ」形式。
// 標準 HID の「Usage ID を 8 個並べる」配列ではない。
//   @0      : modifier (8 bit)
//   @1..@14 : Usage 0x04..0x73 の 112 ビット (1 bit = 1 Usage)
// report_data[1 + (usage - 0x04) / 8] の ((usage - 0x04) % 8) ビット目が立つ。
// Usage ID の配列として読むと e→m / k→a のように別のキーとして解釈され、
// Esc/Enter が永久に来なくなる (2026-11-22 実測)。
static bool hk_is_usage_pressed(const uint8_t* report_data, uint8_t usage) {
    if (usage < 0x04 || usage > 0x73) return false;
    uint8_t bit = (uint8_t) (usage - 0x04);
    uint8_t byte_index = (uint8_t) (1 + (bit >> 3));
    uint8_t mask = (uint8_t) (1u << (bit & 7));
    return (report_data[byte_index] & mask) != 0;
}

// その Usage が押されているか (report_data 全体を見る)
static void hk_reset(const char* why) {
    if (hk_state != HK_IDLE && why != nullptr) {
        remote_log_eventf("HOTKEY reset %s buf=%s", why, hk_buf);
    }
    hk_state = HK_IDLE;
    hk_state_us = 0;
    hk_prefix_release_us = 0;
    hk_buf_len = 0;
    hk_buf[0] = '\\0';
    oled_set_hotkey_mode(false, nullptr, 0);
}

static void hk_update_oled(void) {
    int rem = 0;
    uint64_t now = time_us_64();
    if (hk_state == HK_ARMED) {
        uint64_t d = (now - hk_state_us);
        rem = (d >= HOTKEY_ARMED_TIMEOUT_US) ? 0
              : (int) ((HOTKEY_ARMED_TIMEOUT_US - d) / 1000000ULL);
    } else if (hk_state == HK_TYPING) {
        uint64_t d = (now - hk_state_us);
        rem = (d >= HOTKEY_TYPING_TIMEOUT_US) ? 0
              : (int) ((HOTKEY_TYPING_TIMEOUT_US - d) / 1000000ULL);
    }
    oled_set_hotkey_mode(true, hk_buf, rem);
}

// 【2026-11-22】タイムアウトのカウントダウンを毎秒更新する。
// hk_update_oled() はキー入力時にしか呼ばれないため、放置すると
// "(4s)" の表示が止まったままになる (実測)。
// ble_hid_task から 1 秒ごとに呼ぶ
static void hk_tick(void) {
    static uint64_t last_update_us = 0;
    if (hk_state != HK_ARMED && hk_state != HK_TYPING) return;
    uint64_t now = time_us_64();

    // 【2026-11-22】タイムアウトの判定もここで行う。
    // 以前は ble_hid_check_hotkey() (= キー入力時) にしか判定が無かったため、
    // 放置すると 0s を表示したままモードに居座った (実測)。
    // キーが来なくても時間だけで抜けるようにする
    const uint64_t limit = (hk_state == HK_ARMED) ? HOTKEY_ARMED_TIMEOUT_US
                                                  : HOTKEY_TYPING_TIMEOUT_US;
    if ((now - hk_state_us) > limit) {
        remote_log_eventf("HOTKEY timeout (%s) buf=%s",
                          (hk_state == HK_ARMED) ? "armed" : "typing", hk_buf);
        hk_reset(nullptr);
        return;
    }

    if ((now - last_update_us) < 900000ULL) return;
    last_update_us = now;
    hk_update_oled();
}

// バッファに 1 文字足す (小文字化)
static void hk_push_char(char c) {
    if (hk_buf_len >= HOTKEY_BUF_MAX) return;
    if (c >= 'A' && c <= 'Z') c = (char) (c - 'A' + 'a');
    hk_buf[hk_buf_len++] = c;
    hk_buf[hk_buf_len] = '\\0';
}

// スペースを除いた比較用の文字列を作る
static void hk_compact(char* out, size_t out_size) {
    size_t j = 0;
    for (size_t i = 0; i < hk_buf_len && j + 1 < out_size; i++) {
        if (hk_buf[i] == ' ') continue;
        out[j++] = hk_buf[i];
    }
    out[j] = '\\0';
}

// コマンドを解析して実行する。戻り値 true = 実行した (モード終了)
static bool hk_execute(void) {
    char cmd[HOTKEY_BUF_MAX + 1];
    hk_compact(cmd, sizeof(cmd));

    remote_log_eventf("HOTKEY exec buf=%s cmd=%s", hk_buf, cmd);

    if (cmd[0] == '\\0') return false;

    // exit / e / quit / q : 抜けるだけ
    if (strcmp(cmd, "exit") == 0 || strcmp(cmd, "e") == 0 ||
        strcmp(cmd, "quit") == 0 || strcmp(cmd, "q") == 0) {
        hk_reset(nullptr);
        return true;
    }

    // s1..s4 : スロット切替
    // 【2026-11-22】カレントスロットを指定した場合は何もしない。
    // ble_switch_slot() は同一スロットを「電波 ON/OFF のトグル」として扱う
    // (旧 F キー方式の名残)。今は bt / bt toggle がその役目なので、
    // s1 で s1 に居るときに BT が切れるのは直感に反する
    if (cmd[0] == 's' && cmd[1] >= '1' && cmd[1] <= '4' && cmd[2] == '\\0') {
        int slot = cmd[1] - '1';
        if (slot == current_slot) {
            char msg[32];
            snprintf(msg, sizeof(msg), "Already Slot %d", slot + 1);
            oled_show_toast(msg, 2000);
            remote_log_eventf("HOTKEY slot=%d already (ignored)", slot + 1);
            return true;
        }
        send_all_release_reports();
        remote_log_eventf("HOTKEY slot=%d (cmd)", slot + 1);
        ble_switch_slot(slot);
        return true;
    }

    // p1..p4 : ペアリングモード (カレントスロットのみ)
    if (cmd[0] == 'p' && cmd[1] >= '1' && cmd[1] <= '4' && cmd[2] == '\\0') {
        int slot = cmd[1] - '1';
        send_all_release_reports();
        remote_log_eventf("HOTKEY pairing=%d (cmd)", slot + 1);
        ble_enter_pairing_mode(slot);
        return true;
    }

    // clear 1..4 / clear all / clearall
    if (strncmp(cmd, "clear", 5) == 0) {
        const char* arg = cmd + 5;
        if (strcmp(arg, "all") == 0) {
            send_all_release_reports();
            remote_log_eventf("HOTKEY clear all (cmd)");
            ble_clear_bonds();
            return true;
        }
        if (arg[0] >= '1' && arg[0] <= '4' && arg[1] == '\\0') {
            int slot = arg[0] - '1';
            send_all_release_reports();
            remote_log_eventf("HOTKEY clear slot=%d (cmd)", slot + 1);
            ble_clear_slot_bonds(slot);
            return true;
        }
        oled_show_toast("clear 1-4 / all", 2000);
        return false;
    }

    // os [w|m|i|a] : カレントスロットの OS 表示を手動設定する
    // 引数なしなら現在値をトーストで見せる。自動判定が外れたときの上書き用
    if (strncmp(cmd, "os", 2) == 0) {
        const char* arg = cmd + 2;
        char cur = slot_os[current_slot];
        if (arg[0] == '\\0') {
            char msg[32];
            snprintf(msg, sizeof(msg), "Slot%d OS=%c", current_slot + 1,
                     (cur == '-' ? '?' : cur));
            oled_show_toast(msg, 2500);
            remote_log_eventf("HOTKEY os show slot=%d os=%c", current_slot + 1, cur);
            return true;
        }
        char want = arg[0];
        if (want >= 'A' && want <= 'Z') want = (char) (want - 'A' + 'a');
        char os_char = 0;
        if (want == 'w') os_char = 'W';      // Windows
        else if (want == 'm') os_char = 'M'; // macOS
        else if (want == 'i') os_char = 'I'; // iOS/iPadOS
        else if (want == 'a') os_char = 'A'; // Android
        else if (want == '-') os_char = '-'; // 未設定に戻す
        if (os_char == 0 || arg[1] != '\\0') {
            oled_show_toast("os w|m|i|a|-", 2000);
            return true;
        }
        slot_os[current_slot] = os_char;
        oled_set_slot_os(current_slot, os_char);
        schedule_save_slot_os(); // 2秒安定後にFlashへ遅延保存
        char msg[32];
        snprintf(msg, sizeof(msg), "Slot%d OS -> %c", current_slot + 1, os_char);
        oled_show_toast(msg, 2500);
        remote_log_eventf("HOTKEY os set slot=%d os=%c", current_slot + 1, os_char);
        return true;
    }

    // bt / bt toggle : カレントスロットの電波 ON/OFF をトグル
    // bt status      : 状態表示
    //
    // 【2026-11-22】以前は "bt on" と "bt off" を用意していたが、どちらも
    // 同じトグル動作だったため「off と打ったのに on になる」ことがあった。
    // 嘘をつかないよう、トグルは "bt" 1 語に統一する
    if (strncmp(cmd, "bt", 2) == 0) {
        const char* arg = cmd + 2;
        if (strcmp(arg, "status") == 0) {
            const bool radio_off_now = (current_state == BLE_STATE_STANDBY_SILENT);
            char msg[32];
            snprintf(msg, sizeof(msg), "Radio:%s Slot%d%s",
                     radio_off_now ? "OFF" : "ON ",
                     current_slot + 1,
                     ble_hid_is_connected() ? " Conn" : "");
            oled_show_toast(msg, 3000);
            remote_log_eventf("HOTKEY bt status radio_off=%d conn=%d slot=%d state=%d",
                              radio_off_now ? 1 : 0,
                              ble_hid_is_connected() ? 1 : 0,
                              current_slot + 1, (int) current_state);
            return true;
        }
        if (arg[0] == '\\0' || strcmp(arg, "toggle") == 0) {
            // 同一スロットへの切替要求 = 電波 ON/OFF のトグル
            remote_log_eventf("HOTKEY bt toggle state=%d", (int) current_state);
            ble_switch_slot(current_slot);
            return true;
        }
        oled_show_toast("bt | bt status", 2000);
        return false;
    }

    {
        char msg[32];
        snprintf(msg, sizeof(msg), "? %s", hk_buf);
        oled_show_toast(msg, 2000);
    }
    remote_log_eventf("HOTKEY unknown buf=%s", hk_buf);
    return false;
}

bool ble_hid_check_hotkey(uint8_t interface, const uint8_t* report_with_id, uint8_t len) {
    (void)interface;
    // キーボードレポートは ID(1) + modifier(1) + 112bit(14) = 16 バイト
    if (len < 16) return false;

    uint8_t report_id = report_with_id[0];
    const uint8_t* report_data = report_with_id + 1;

    if (report_id != 2) return false; // キーボードのみ

    uint8_t modifier = report_data[0];
    const bool shift = (modifier & HK_MOD_SHIFT) != 0;
    const bool ctrl = (modifier & HK_MOD_CTRL) != 0;
    const bool gui = (modifier & HK_MOD_GUI) != 0;
    const bool alt = (modifier & HK_MOD_ALT) != 0;
    const uint64_t now = time_us_64();

    // 何かキーが押されているか (ビットマップ全体)
    bool any_key = false;
    for (int i = 1; i <= 14; i++) {
        if (report_data[i] != 0) { any_key = true; break; }
    }

    bool consumed = (hk_state != HK_IDLE);
    bool reset_now = false;

    // 【重要】早期 return はしない。末尾で必ず hk_prev_keys を更新する。
    // 早期 return するとエッジ検出が壊れ、押しっぱなしのキーが毎回「新規」と
    // 判定されて sssss のように連打になる
    switch (hk_state) {
        case HK_IDLE: {
            consumed = false;
            // 3 修飾キーが揃っていて、かつ他のキーが押されていない
            if (ctrl && gui && alt && !any_key) {
                hk_state = HK_PREFIX_HOLD;
                hk_state_us = now;
                hk_prefix_release_us = 0;
                // 【2026-11-24】ここで消費してはいけない。3 つ目を押した瞬間の
                // レポートには「その修飾キーの押下」が入っており、消費すると
                // ホストは修飾キーが押されたことを知らないまま次のキーを受け取る。
                // 実測: Ctrl+Alt+Cmd+F12 を押すとホストには Ctrl+Alt+F12 が届いた
                // (Cmd の押下が消えた)。プレフィックス待機中は常に通す
                consumed = false;
            }
            break;
        }
        case HK_PREFIX_HOLD: {
            // 【2026-11-24】待機中は常に通す。修飾キーの押下/離上をホストへ
            // 届けておかないと、中断時 (別キーが押された) に修飾キーが欠けた
            // 状態のショートカットがホストへ渡ってしまう
            consumed = false;
            if (!ctrl && !gui && !alt) {
                // 3つとも離れた → モード成立
                hk_state = HK_ARMED;
                hk_state_us = now;
                hk_update_oled();
                remote_log_eventf("HOTKEY armed");
                break;
            }
            if (hk_prefix_release_us == 0 && (!ctrl || !gui || !alt)) {
                hk_prefix_release_us = now;
            }
            bool abort = false;
            if (hk_prefix_release_us != 0 &&
                (now - hk_prefix_release_us) > HOTKEY_PREFIX_RELEASE_US) {
                remote_log_eventf("HOTKEY prefix-timeout");
                abort = true;
            }
            if (!abort && any_key) {
                remote_log_eventf("HOTKEY prefix-abort");
                abort = true;
            }
            if (abort) reset_now = true;
            break;
        }
        case HK_ARMED: {
            consumed = true;
            if ((now - hk_state_us) > HOTKEY_ARMED_TIMEOUT_US) {
                remote_log_eventf("HOTKEY armed-timeout");
                reset_now = true;
                break;
            }
            if (ctrl || gui || alt) {
                remote_log_eventf("HOTKEY armed-mod");
                reset_now = true;
                break;
            }
            // 新しく押されたキーを 1 つ拾う
            for (uint8_t usage = 0x04; usage <= 0x73; usage++) {
                if (!hk_is_usage_pressed(report_data, usage)) continue;
                uint8_t bit = (uint8_t) (usage - 0x04);
                uint8_t byte_index = (uint8_t) (bit >> 3);
                uint8_t mask = (uint8_t) (1u << (bit & 7));
                if (hk_prev_keys[byte_index] & mask) continue; // 既に押されていた

                if (usage == 0x29) { // Esc
                    remote_log_eventf("HOTKEY esc");
                    reset_now = true;
                    break;
                }
                char c = hk_keycode_to_char(usage, shift);
                if (c != 0) {
                    hk_state = HK_TYPING;
                    hk_state_us = now;
                    hk_push_char(c);
                    hk_update_oled();
                    break;
                }
            }
            break;
        }
        case HK_TYPING: {
            consumed = true;
            if ((now - hk_state_us) > HOTKEY_TYPING_TIMEOUT_US) {
                remote_log_eventf("HOTKEY typing-timeout");
                reset_now = true;
                break;
            }
            if (ctrl || gui || alt) {
                remote_log_eventf("HOTKEY typing-mod");
                reset_now = true;
                break;
            }
            for (uint8_t usage = 0x04; usage <= 0x73; usage++) {
                if (!hk_is_usage_pressed(report_data, usage)) continue;
                uint8_t bit = (uint8_t) (usage - 0x04);
                uint8_t byte_index = (uint8_t) (bit >> 3);
                uint8_t mask = (uint8_t) (1u << (bit & 7));
                if (hk_prev_keys[byte_index] & mask) continue; // 押しっぱなし・リピート

                if (usage == 0x29) { // Esc
                    remote_log_eventf("HOTKEY esc");
                    reset_now = true;
                    break;
                }
                if (usage == 0x2A) { // Backspace
                    if (hk_buf_len > 0) hk_buf[--hk_buf_len] = 0;
                    hk_state_us = now;
                    hk_update_oled();
                    break;
                }
                if (usage == 0x28 || usage == 0x58) { // Enter / Keypad Enter
                    // 【2026-11-22】Enter は成否に関わらずモードを抜ける。
                    // 以前は不明コマンドで TYPING に留まったため、バッファが
                    // 残ったまま Enter を押すと同じ内容が再実行された
                    // (実測: 17:46 "a" が 7 回連続 exec)。失敗はトーストで知らせる
                    hk_execute();
                    hk_state = HK_CONSUMED;
                    hk_state_us = now;
                    oled_set_hotkey_mode(false, nullptr, 0);
                    break;
                }
                char c = hk_keycode_to_char(usage, shift);
                if (c != 0) {
                    hk_push_char(c);
                    hk_state_us = now;
                    hk_update_oled();
                    break;
                }
            }
            break;
        }
        case HK_CONSUMED: {
            consumed = true;
            // 【2026-11-22】実行後は「全キーが離れる」まで待つ。
            // Enter を押しっぱなしにするとキーリピートで押下が続くため、
            // 離れるまで IDLE に戻さない (戻すと同じコマンドが連打される)
            if (!ctrl && !gui && !alt && !any_key) {
                hk_state = HK_IDLE;
                hk_state_us = 0;
                hk_buf_len = 0;
                hk_buf[0] = 0;
                oled_set_hotkey_mode(false, nullptr, 0);
            }
            break;
        }
        default: {
            reset_now = true;
            consumed = false;
            break;
        }
    }

    // 前回のキー状態を保存 (エッジ検出用)。全経路がここを通る
    for (int i = 1; i <= 14; i++) hk_prev_keys[i - 1] = report_data[i];

    if (reset_now) {
        hk_reset("state");
        consumed = (hk_state != HK_IDLE);
    }
    return consumed;
}

"""),
    ("static void ble_hid_kick_reconnect_locked(void);",
     "static void ble_hid_kick_reconnect_locked(void);\nstatic void hk_tick(void); // 【2026-11-22】ホットキー残り秒数の定期更新"),
    # タイムアウトのカウントダウンを毎秒更新する (キー入力時だけだと止まって見える)
    ("static void ble_hid_task_locked(void) {\n    static uint64_t last_countdown_check_us = 0;\n    uint64_t now_us = time_us_64();",
     "static void ble_hid_task_locked(void) {\n    static uint64_t last_countdown_check_us = 0;\n    uint64_t now_us = time_us_64();\n\n    // 【2026-11-22】ホットキーモードの残り秒数を毎秒更新する\n    hk_tick();"),
])

# --- 2026-11-22 (wake93): OLED Line3 にホットキーモードの入力を出す ---
patch(WT + '/firmware/src/oled.cc', [
    ("""static char ui_toast_msg[32] = "";
static uint32_t ui_toast_until_ms = 0;""",
     """static char ui_toast_msg[32] = "";
static uint32_t ui_toast_until_ms = 0;
// 【2026-11-22】ホットキーモード (Cmd+Ctrl+Alt を離した後) の入力バッファ表示。
// Line3 を占有し、残り秒数も出す。空なら通常の Line3 表示に戻る
static char ui_hotkey_buf[24] = "";
static volatile int ui_hotkey_rem_sec = 0;
static volatile bool ui_hotkey_active = false;"""),
    ("""void oled_show_toast(const char* toast_msg, uint32_t duration_ms) {""",
     """// 【2026-11-22】ホットキーモードの入力バッファを Line3 に表示する。
// active=false で通常表示に戻る。rem_sec は残り秒数 (タイムアウト表示用)
void oled_set_hotkey_mode(bool active, const char* buf, int rem_sec) {
    ui_hotkey_active = active;
    if (buf != nullptr) {
        strncpy(ui_hotkey_buf, buf, sizeof(ui_hotkey_buf) - 1);
        ui_hotkey_buf[sizeof(ui_hotkey_buf) - 1] = 0;
    } else {
        ui_hotkey_buf[0] = 0;
    }
    ui_hotkey_rem_sec = rem_sec;
}

void oled_show_toast(const char* toast_msg, uint32_t duration_ms) {"""),
    ("    char line3[32];\n    if (ui_toast_until_ms > now_ms && ui_toast_msg[0] != '\\0') {",
     "    char line3[32];\n    if (ui_hotkey_active) {\n        // ホットキーモード中は Line3 を占有する。例: \"$ s2            (4s)\"\n        snprintf(line3, sizeof(line3), \"$ %-15.15s (%ds)\", ui_hotkey_buf, ui_hotkey_rem_sec);\n    } else if (ui_toast_until_ms > now_ms && ui_toast_msg[0] != '\\0') {"),
])

patch(WT + '/firmware/src/oled.h', [
    ("void oled_show_toast(const char* toast_msg, uint32_t duration_ms);",
     "void oled_show_toast(const char* toast_msg, uint32_t duration_ms);\n// 【2026-11-22】ホットキーモードの入力バッファ表示。active=false で通常に戻る\nvoid oled_set_hotkey_mode(bool active, const char* buf, int rem_sec);"),
])

# --- 2026-11-22 (wake97): 切替直後の 3 秒ロックを撤去 ---
# 旧方式はキーを押している間ずっと ble_switch_slot() が呼ばれるため、
# 2 回目以降を弾く必要があった。新方式 (プレフィックス + Enter) は
# 1 コマンド 1 実行なので暴発せず、短時間の連続切替は意図的な操作とみなせる。
patch(WT + "/firmware/src/ble_hid.cc", [
    ("""    // 切替・ON/OFFトグル直後の連続操作を禁止（BT 状態の不整合防止）。
    // 受け付けた時点から SWITCH_LOCK_US の間は切替系ホットキーを無視する
    uint64_t now_us = time_us_64();
    if (switch_lock_until_us != 0 && now_us < switch_lock_until_us) {
        printf("[BT] Slot switch locked (%llu ms left)\\r\\n",
               (unsigned long long)((switch_lock_until_us - now_us) / 1000));
        oled_show_toast("Can't switch now", 1500);
        remote_log_eventf("SWITCH-LOCKED ignored slot=%d", slot + 1);
        return;
    }
    switch_lock_until_us = now_us + SWITCH_LOCK_US;

    ble_lock();
    ble_switch_slot_locked(slot);""",
     """    // 【2026-11-22】切替直後の 3 秒ロックを撤去した。
    // 旧方式はキーを押している間ずっと呼ばれるため 2 回目以降を弾く必要が
    // あったが、新方式は 1 コマンド 1 実行なので暴発せず、短時間の連続切替は
    // 意図的な操作とみなせる
    ble_switch_slot_locked(slot);"""),
    ("""// スロット切替・ON/OFF トグルの受付禁止時間 (3 秒)。切替直後の連続操作による
// BT 状態の不整合を防ぐ保険。全消去・ボンド消去・ペアリングは対象外
#define SWITCH_LOCK_US (3000000ULL)
static uint64_t switch_lock_until_us = 0;""", ""),
])


# --- 2026-11-22 (wake98): BLE 経路で Windows スロットの縦スクロールを反転 ---
# macOS/Android/iOS は自然スクロールが既定、Windows は逆のため、同じ物理操作で
# 同じ方向にスクロールさせるには Windows 側だけ符号を反転する。
# USB 経路は対象外 (このプロジェクトは BLE 主体で、USB はおまけの位置づけ)。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("static bool do_send_report_ble(uint8_t interface, const uint8_t* report_with_id, uint8_t len) {",
     """// 【2026-11-22】マウスの縦スクロールの符号を反転する (BLE 経路専用)。
// Windows スロットのみ do_send_report_ble() から呼ばれる。
// 理由: macOS/Android/iOS は「自然スクロール」が既定で、物理的な指の動きと
// 画面の動きが一致する。Windows は逆が既定のため、同じ物理操作で同じ方向に
// スクロールさせるには Windows 側だけ符号を反転する必要がある。
//
// マウスレポートの構造 (our_descriptor.cc):
//   [0] buttons / [1-2] X / [3-4] Y / [5-6] Wheel / [7-8] AC Pan
// 横スクロール (AC Pan) は対象外。
//
// USB 経路 (do_send_report_usb) は対象外。
void ble_hid_transform_mouse_report(uint8_t* data, uint8_t len) {
    // data は report_id を含まない生データ。縦スクロール (Wheel) の符号を反転する。
    // OS 判定は呼び出し側 (do_send_report_ble) で行う
    if (len < 7) return; // Wheel まで無い

    int16_t wheel = (int16_t) (data[5] | (data[6] << 8));
    if (wheel == 0) return;
    wheel = (int16_t) -wheel;
    data[5] = (uint8_t) (wheel & 0xFF);
    data[6] = (uint8_t) ((wheel >> 8) & 0xFF);
}

static bool do_send_report_ble(uint8_t interface, const uint8_t* report_with_id, uint8_t len) {"""),
    ("    return ble_hid_send_report(report_id, report_data, report_len);",
     """    // 【2026-11-22】BLE 経路のみ、Windows スロットでは縦スクロールを反転する。
    // report_data は const なので、変換用にコピーしてから送る
    if (report_id == 1 && report_len >= 7 && slot_os[current_slot] == 'W') {
        uint8_t flipped[MAX_REPORT_SIZE];
        memcpy(flipped, report_data, report_len);
        ble_hid_transform_mouse_report(flipped, report_len);
        return ble_hid_send_report(report_id, flipped, report_len);
    }
    return ble_hid_send_report(report_id, report_data, report_len);"""),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ("// ホットキー判定（スロット切替・ペアリングモード・ボンド消去）",
     """// 【2026-11-22】マウスの縦スクロールの符号を反転する (BLE 経路専用)。
// OS 判定は呼び出し側で行う。data は report_id を含まない生データ
void ble_hid_transform_mouse_report(uint8_t* data, uint8_t len);

// ホットキー判定（スロット切替・ペアリングモード・ボンド消去）"""),
    ("static inline void ble_hid_task(void) {}",
     """static inline void ble_hid_task(void) {}
static inline void ble_hid_transform_mouse_report(uint8_t* data, uint8_t len) {
    (void)data; (void)len;
}"""),
])


# --- 2026-11-24 (wake100): スロット数を 4 → 8 に拡張 ---
# BLE_MAX_SLOTS は ble_hid.h に置き、btstack_config.h の NVM_NUM_DEVICE_DB_ENTRIES と
# 一致することを ble_hid.cc の static_assert で担保する (片方だけ変える事故の防止)。
# ENABLE_BLE の外に置くのは、OLED 側が BLE オフのビルドでも参照するため。
patch(WT + '/firmware/src/btstack_config.h', [
    ("#define MAX_NR_LE_DEVICE_DB_ENTRIES 4\n#define NVM_NUM_DEVICE_DB_ENTRIES   4",
     "// 【2026-11-24】4 → 8。スロット数を 8 に拡張するため。\n"
     "// Flash の TLV 領域は 12KB (PICO_FLASH_BANK_STORAGE_OFFSET=0x1FD000) あり、\n"
     "// 1 エントリ約 100 バイトなので 8 でも余裕がある\n"
     "#define MAX_NR_LE_DEVICE_DB_ENTRIES 8\n#define NVM_NUM_DEVICE_DB_ENTRIES   8"),
    ("#define MAX_NR_WHITELIST_ENTRIES 1\n#define MAX_NR_SM_LOOKUP_ENTRIES 3",
     "// 【2026-11-24】リゾルビングリストも DB と同数にする。\n"
     "// これが 4 だと 5 台目以降の RPA ホストを accept list で照合できない\n"
     "#define MAX_NR_WHITELIST_ENTRIES 8\n"
     "// SM のルックアップはペアリング処理中の一時テーブル。同時ペアリングは 1 台\n"
     "// だが、DB サイズに合わせて余裕を持たせる\n"
     "#define MAX_NR_SM_LOOKUP_ENTRIES 8"),
])

patch(WT + '/firmware/src/ble_hid.h', [
    ("typedef bool (*ble_send_report_fn_t)(uint8_t interface, const uint8_t* report_with_id, uint8_t len);",
     "// 【2026-11-24】スロット数。BLE 側と OLED 側の両方が参照する。\n"
     "// btstack_config.h の NVM_NUM_DEVICE_DB_ENTRIES と必ず一致させること。\n"
     "// ENABLE_BLE の外に置く: OLED 側は BLE オフのビルドでもこの値を参照するため\n"
     "#define BLE_MAX_SLOTS 8\n\n"
     "typedef bool (*ble_send_report_fn_t)(uint8_t interface, const uint8_t* report_with_id, uint8_t len);"),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ("#define MAX_SLOTS NVM_NUM_DEVICE_DB_ENTRIES",
     "// 【2026-11-24】スロット数を 8 に拡張。ble_hid.h の BLE_MAX_SLOTS と\n"
     "// btstack_config.h の NVM_NUM_DEVICE_DB_ENTRIES に一致させる\n"
     "#define MAX_SLOTS BLE_MAX_SLOTS\n"
     "static_assert(MAX_SLOTS == NVM_NUM_DEVICE_DB_ENTRIES,\n"
     "              \"BLE_MAX_SLOTS must match NVM_NUM_DEVICE_DB_ENTRIES\");"),
    ("static char slot_os[MAX_SLOTS] = {'-', '-', '-', '-'};",
     "// 【2026-11-24】スロット数が可変になったので実行時初期化にした。\n"
     "// 固定初期化子 {'-','-','-','-'} だと 5 個目以降が 0 (NUL) になり表示が壊れる\n"
     "static char slot_os[MAX_SLOTS];"),
    ("    for (int i = 0; i < 4; i++) {\n"
     "        oled_set_slot_bonded(i, (slot_bonded_mask & (1 << i)) != 0);\n"
     "        oled_set_slot_os(i, slot_os[i]);\n"
     "    }",
     "    // 【2026-11-24】4 固定だとスロット 5-8 の表示が初期化されない\n"
     "    for (int i = 0; i < MAX_SLOTS; i++) {\n"
     "        oled_set_slot_bonded(i, (slot_bonded_mask & (1 << i)) != 0);\n"
     "        oled_set_slot_os(i, slot_os[i]);\n"
     "    }"),
    ("    for (int i = 0; i < 4; i++) {\n"
     "        oled_set_slot_bonded(i, false);\n"
     "        slot_os[i] = '-';\n"
     "        oled_set_slot_os(i, '-');\n"
     "    }",
     "    // 【2026-11-24】4 固定だとスロット 5-8 のボンド表示と OS が消えない\n"
     "    for (int i = 0; i < MAX_SLOTS; i++) {\n"
     "        oled_set_slot_bonded(i, false);\n"
     "        slot_os[i] = '-';\n"
     "        oled_set_slot_os(i, '-');\n"
     "    }"),
    ("// コマンドを解析して実行する。戻り値 true = 実行した (モード終了)",
     "// 【2026-11-24】数字 1 文字をスロット番号に変換する。範囲外なら -1。\n"
     "// MAX_SLOTS が 8 なので '1'..'8' を受け付ける\n"
     "static int hk_digit_to_slot(char c) {\n"
     "    if (c < '1' || c > '9') return -1;\n"
     "    int slot = c - '1';\n"
     "    return (slot < MAX_SLOTS) ? slot : -1;\n"
     "}\n"
     "\n"
     "// コマンドを解析して実行する。戻り値 true = 実行した (モード終了)"),
    ("    // s1..s4 : スロット切替",
     "    // s1..s8 : スロット切替"),
    ("    if (cmd[0] == 's' && cmd[1] >= '1' && cmd[1] <= '4' && cmd[2] == '\\0') {\n        int slot = cmd[1] - '1';",
     "    if (cmd[0] == 's' && cmd[2] == '\\0' && hk_digit_to_slot(cmd[1]) >= 0) {\n        int slot = hk_digit_to_slot(cmd[1]);"),
    ("    // p1..p4 : ペアリングモード (カレントスロットのみ)\n"
     "    if (cmd[0] == 'p' && cmd[1] >= '1' && cmd[1] <= '4' && cmd[2] == '\\0') {\n        int slot = cmd[1] - '1';",
     "    // p1..p8 : ペアリングモード (カレントスロットのみ)\n"
     "    if (cmd[0] == 'p' && cmd[2] == '\\0' && hk_digit_to_slot(cmd[1]) >= 0) {\n        int slot = hk_digit_to_slot(cmd[1]);"),
    ("    // clear 1..4 / clear all / clearall",
     "    // clear 1..8 / clear all / clearall"),
    ("        if (arg[0] >= '1' && arg[0] <= '4' && arg[1] == '\\0') {\n            int slot = arg[0] - '1';",
     "        if (arg[1] == '\\0' && hk_digit_to_slot(arg[0]) >= 0) {\n            int slot = hk_digit_to_slot(arg[0]);"),
    ('        oled_show_toast("clear 1-4 / all", 2000);',
     '        oled_show_toast("clear 1-8 / all", 2000);'),
])

patch(WT + '/firmware/src/oled.cc', [
    ("static volatile bool ui_slot_bonded[4] = {false, false, false, false};\n"
     "static volatile char ui_slot_os[4] = {'-', '-', '-', '-'};",
     "// 【2026-11-24】スロット数を 8 に拡張 (ble_hid.h の BLE_MAX_SLOTS)。\n"
     "// OLED は Line1 に 1-4、Line2 に 5-8 を出す\n"
     "static volatile bool ui_slot_bonded[BLE_MAX_SLOTS];\n"
     "static volatile char ui_slot_os[BLE_MAX_SLOTS];"),
    ("    if (slot < 4 && ui_slot_bonded[slot] != bonded) {",
     "    if (slot < BLE_MAX_SLOTS && ui_slot_bonded[slot] != bonded) {"),
    ("    if (slot < 4 && ui_slot_os[slot] != os_char) {",
     "    if (slot < BLE_MAX_SLOTS && ui_slot_os[slot] != os_char) {"),
    ("    // Line 1: 各スロット状態 1:%c%c 2:%c%c 3:%c%c 4:%c%c\n"
     "    // (各 glyph は 6px 幅のため、最大 21 chars まで描画)\n"
     "    char line1[24];\n"
     "    char s_os[4];\n"
     "    char s_sym[4];\n"
     "    for (int i = 0; i < 4; i++) {",
     "    // Line 1/2: 各スロット状態 (Line1 に 1-4、Line2 に 5-8)\n"
     "    // (各 glyph は 6px 幅のため、最大 21 chars まで描画)\n"
     "    char line1[24];\n"
     "    char line2[24];\n"
     "    char s_os[BLE_MAX_SLOTS];\n"
     "    char s_sym[BLE_MAX_SLOTS];\n"
     "    for (int i = 0; i < BLE_MAX_SLOTS; i++) {"),
    ("    // Line 2: USB 入力デバイス種別 \\x86 1:MS    \\x86 2:KBD  (21 chars)\n"
     "    char line2[24];\n"
     "    // P1/P2 の区切りは 2 スペース。右端 col18..20 は WiFi 状態 (BL-39) 用に空ける\n"
     "    snprintf(line2, sizeof(line2), \"\\x86 1:%-3.3s  \\x86 2:%-3.3s\", ui_p1_dev, ui_p2_dev);",
     "    // Line 2: スロット 5-8 の状態 (2026-11-24 追加)。\n"
     "    // USB デバイス情報は Line3 のフリップ表示へ移した\n"
     "    snprintf(line2, sizeof(line2), \"%c%c%c%c %c%c%c%c %c%c%c%c %c%c%c%c\",\n"
     "             '5', (ui_current_slot == 4) ? '>' : ':', s_os[4], s_sym[4],\n"
     "             '6', (ui_current_slot == 5) ? '>' : ':', s_os[5], s_sym[5],\n"
     "             '7', (ui_current_slot == 6) ? '>' : ':', s_os[6], s_sym[6],\n"
     "             '8', (ui_current_slot == 7) ? '>' : ':', s_os[7], s_sym[7]);"),
    ("    char line3[32];\n    if (ui_hotkey_active) {",
     "    char line3[32];\n"
     "    // 【2026-11-24】ピアアドレス (17 文字 + アイコン 2) は col0-18 まで使い、\n"
     "    // 右端 col18-20 の WiFi 欄と 2 文字分重なる。重ねて描くとアドレスが\n"
     "    // 読めなくなるので、アドレス表示中は WiFi を描かない\n"
     "    bool line3_is_peer = false;\n"
     "    if (ui_hotkey_active) {"),
    ("    } else if (ui_bt_state == OLED_BT_CONNECTED && ui_peer_addr[0] != '\\0') {\n"
     "        snprintf(line3, sizeof(line3), \"\\x7F %-18.18s\", ui_peer_addr);",
     "    } else if ((ui_bt_state == OLED_BT_CONNECTED && ui_peer_addr[0] != '\\0') ||\n"
     "               ui_p1_dev[0] != '-' || ui_p2_dev[0] != '-') {\n"
     "        // 【2026-11-24】USB デバイス情報とピアアドレスを 5 秒ごとに交互表示する。\n"
     "        // 4 行を使い切っており (Line1=1-4 / Line2=5-8 / Line3=通知)、両方を\n"
     "        // 同時に出す余裕がないため。頻繁に見る情報ではないので交互で足りる。\n"
     "        // 優先順位: ホットキー入力 > トースト > このフリップ\n"
     "        const bool show_peer = (ui_bt_state == OLED_BT_CONNECTED &&\n"
     "                                ui_peer_addr[0] != '\\0');\n"
     "        // 2 秒では切り替わりが早すぎて読みづらい (実機の感想)。\n"
     "        // 頻繁に見る情報ではないので 5 秒に落ち着かせた\n"
     "        const bool flip_peer = ((now_ms / 5000) & 1) == 0;\n"
     "        if (show_peer &&\n"
     "            (flip_peer || (ui_p1_dev[0] == '-' && ui_p2_dev[0] == '-'))) {\n"
     "            line3_is_peer = true;\n"
     "            snprintf(line3, sizeof(line3), \"\\x7F %-18.18s\", ui_peer_addr);\n"
     "        } else {\n"
     "            snprintf(line3, sizeof(line3), \"\\x86 1:%-3.3s \\x86 2:%-3.3s\",\n"
     "                     ui_p1_dev, ui_p2_dev);\n"
     "        }"),
    ("    if (ui_wifi_str[0] != '\\0') {\n        draw_string_6x8(18 * 6, 16, ui_wifi_str);\n    }",
     "    // 【2026-11-24】WiFi 状態は Line2 がスロット 5-8 になったため Line3 右端へ移した。\n"
     "    // ただしピアアドレス表示中 (col18 まで使う) は重なるので描かない\n"
     "    if (ui_wifi_str[0] != '\\0' && !line3_is_peer) {\n"
     "        draw_string_6x8(18 * 6, 24, ui_wifi_str);\n"
     "    }"),
])


# --- 2026-11-24 (wake100): 旧 4 スロット TLV レコードからの移行 ---
# スロット数を 8 にすると、旧ファームが Flash に書いたレコードはサイズが合わず
# 「読めない → 全部消える」になる。既存のペアリングを壊さないよう、先頭 4 個を
# 引き継ぐ。btstack_tlv_flash_bank_get_tag は min(buffer_size, tag_len) しか
# コピーしないので、小さいバッファで 1 回読めば先頭から詰まっている。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("static uint8_t slot_bonded_mask = 0;",
     "// 【2026-11-24】スロット 4 → 8 拡張前の TLV レコードサイズ。\n"
     "// 旧ファームの Flash には 4 要素分しか入っていないので、そのまま読むと\n"
     "// サイズ不一致で「ボンド情報が全部消える」。先頭 4 個だけ引き継ぐ移行処理を持つ\n"
     "#define LEGACY_SLOT_COUNT 4\n"
     "\n"
     "static uint8_t slot_bonded_mask = 0;"),
    ("""static void load_slot_salts(void) {
    if (!tlv_impl) return;
    int len = tlv_impl->get_tag(&tlv_context, TLV_TAG_SLOT_SALTS, (uint8_t*)slot_salts, sizeof(slot_salts));
    if (len != sizeof(slot_salts)) {
        memset(slot_salts, 0, sizeof(slot_salts));
    }
}""",
     """static void load_slot_salts(void) {
    if (!tlv_impl) return;
    memset(slot_salts, 0, sizeof(slot_salts));
    int len = tlv_impl->get_tag(&tlv_context, TLV_TAG_SLOT_SALTS, (uint8_t*)slot_salts, sizeof(slot_salts));
    if (len == sizeof(slot_salts)) return;
    // 【2026-11-24】旧 4 スロット形式からの移行。get_tag は
    // min(buffer_size, tag_len) をコピーするので、先頭 LEGACY_SLOT_COUNT 個は
    // すでに入っている。残りは memset 済みの 0 のままでよい
    // (salt はスロット個別の値なので、先頭 4 個を引き継げばペアリングが維持される)
    if (len == LEGACY_SLOT_COUNT) {
        printf("[BT] Migrated slot_salts from 4-slot layout\\r\\n");
        return;
    }
    memset(slot_salts, 0, sizeof(slot_salts));
}"""),
    ("""static void load_slot_peers(void) {
    if (!tlv_impl) return;
    int len = tlv_impl->get_tag(&tlv_context, TLV_TAG_SLOT_PEERS, (uint8_t*)slot_peers, sizeof(slot_peers));
    if (len != sizeof(slot_peers)) {
        memset(slot_peers, 0, sizeof(slot_peers));
    }
}""",
     """static void load_slot_peers(void) {
    if (!tlv_impl) return;
    memset(slot_peers, 0, sizeof(slot_peers));
    int len = tlv_impl->get_tag(&tlv_context, TLV_TAG_SLOT_PEERS, (uint8_t*)slot_peers, sizeof(slot_peers));
    if (len == sizeof(slot_peers)) return;
    // 【2026-11-24】旧ファーム (4 スロット) のレコードを引き継ぐ。
    // get_tag は min(buffer_size, tag_len) をコピーするので先頭 4 個は入っており、
    // スロット番号は先頭から変わらないためそのままでよい
    if (len == (int) sizeof(slot_peer_t) * LEGACY_SLOT_COUNT) {
        printf("[BT] Migrated slot_peers from 4-slot layout (%d -> %d slots)\\r\\n",
               LEGACY_SLOT_COUNT, MAX_SLOTS);
        return;
    }
    memset(slot_peers, 0, sizeof(slot_peers));
}"""),
    ("""    char saved_os[MAX_SLOTS];
    int len = tlv_impl->get_tag(&tlv_context, TLV_TAG_SLOT_OS, (uint8_t*)saved_os, sizeof(saved_os));
    if (len == sizeof(saved_os)) {""",
     """    char saved_os[MAX_SLOTS];
    memset(saved_os, 0, sizeof(saved_os));
    int len = tlv_impl->get_tag(&tlv_context, TLV_TAG_SLOT_OS, (uint8_t*)saved_os, sizeof(saved_os));
    // 【2026-11-24】旧 4 スロット形式 (4 バイト) からの移行。get_tag は
    // 先頭 4 バイトをコピーして 4 を返すので、残りを '-' で埋めればよい
    if (len == LEGACY_SLOT_COUNT) {
        memset(saved_os + LEGACY_SLOT_COUNT, '-', sizeof(saved_os) - LEGACY_SLOT_COUNT);
        len = sizeof(saved_os);
        printf("[BT] Migrated slot_os from 4-slot layout\\r\\n");
    }
    if (len == sizeof(saved_os)) {"""),
])


# --- 2026-11-26 (wake103): rs=0x08 連鎖と bt OFF の上書きを直す ---
# 09:52〜09:53 に st=100 (supervision timeout 1 秒) のまま 7 回切断された。
# 原因は PARAM-REQ の「RESUME から 60 秒間は撃たない」封印。RESUME は
# 10 秒以上入力が空いた後の再開で出るため、通常操作でも発動し、しかも
# 切れて繋がるたびに更新されて封印が永久に延長されていた。
# st が危険域 (<400) のときは封印を無視して優先的に直す。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""        // 【2026-10-31】接続パラメータの再要求。ホスト (macOS) は既定の
        // (12, 4, 100) = 15ms / latency 4 / supervision timeout 1.0 秒 を押し付ける。
        // timeout 1 秒は取りこぼし 13 回で切断 (rs=0x08) になるため、
        // Apple 準拠の値で出し直せるか試す。1 回目は 15ms、2 回目以降は
        // 11.25ms (Apple が HID 向けに許す下限)。30 秒間隔で最大 3 回。
        // 受理されたかは BT PARAM (更新完了ログ) の st= で判定する
        // 復帰直後 (60 秒) は撃たない。スリープ明けはリンクが不安定で、
        // パラメータ更新要求の直後に rs=0x08 が続いた実測がある (2026-11-01 13:20)
        // 【2026-11-16】条件を「latency > 0」から「latency > 0 または
        // timeout が 4 秒未満/不明」に広げた。latency が 0 でも supervision
        // timeout が短ければ同じように切れるため、latency だけを見ると
        // 要求が一度も出ない接続が生まれる (実測: スロット 2 は 0 回だった)
        const bool param_needs_fix = (ble_conn_latency > 0) || (ble_conn_timeout < 400);
        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&
            param_req_count < 3 &&
            (now_us - last_param_req_us) >= 30000000ULL &&
            (last_resume_us == 0 || (now_us - last_resume_us) >= 60000000ULL)) {""",
     """        // 【2026-10-31】接続パラメータの再要求。ホスト (macOS) は既定の
        // (12, 4, 100) = 15ms / latency 4 / supervision timeout 1.0 秒 を押し付ける。
        // timeout 1 秒は取りこぼし 13 回で切断 (rs=0x08) になるため、
        // Apple 準拠の値で出し直せるか試す。1 回目は 15ms、2 回目以降は
        // 11.25ms (Apple が HID 向けに許す下限)。
        // 受理されたかは BT PARAM (更新完了ログ) の st= で判定する
        //
        // 【2026-11-26】**封印条件を「危険度」で分けた**。
        // 以前は RESUME (10 秒以上入力が空いた後の再開) から 60 秒間は
        // 無条件に撃たなかった。スリープ明けのリンク不安定を避ける意図だったが、
        // 通常の入力再開でも RESUME が出るため、st=100 のまま 60 秒間
        // 手が出せず、その間に rs=0x08 で 7 回切断される実測があった
        // (2026-11-26 09:52〜09:53)。しかも切れて繋がるたびに RESUME が
        // 更新されるので封印が永久に延長されていた。
        //
        // st が 400 (4 秒) 未満なら「危険」とみなし、RESUME の封印を無視する。
        // 安全域 (st>=400) のときだけ従来どおり 60 秒待つ。
        // 【2026-11-16】条件を「latency > 0」から「latency > 0 または
        // timeout が 4 秒未満/不明」に広げた。latency が 0 でも supervision
        // timeout が短ければ同じように切れるため、latency だけを見ると
        // 要求が一度も出ない接続が生まれる (実測: スロット 2 は 0 回だった)
        //
        // 【2026-12-09】**判定を st だけに絞り、閾値を 200 (2 秒) に下げた**。
        // 12/09 12:17 の再起動直後から macOS が ci=6 lat=44 st=200 を押し付ける
        // ようになり、こちらの st=400 要求を 0.13 秒後に必ず上書きし返すように
        // なった (実測 13:29:08 PARAM-REQ -> 08.096 st=200 -> 12.539 st=400
        // -> 12.678 st=200)。旧条件 (st<400 で危険) では毎回
        // 「要求 4 回 -> PARAM-GIVEUP -> 切断」を 15〜19 秒周期で繰り返し、
        // 1 回あたり 3.5 秒の切断窓ができていた (49 分で 27 回, rs=0x16 =
        // 自分から切った)。この間 fl=0x1F (接続/暗号化/3 report ready) で
        // rtt=8ms とリンク自体は健全だった。st=200 は十分に安全なので
        // 「1 秒未満」だけを危険とみなす。latency>0 だけでは要求しない。
        const bool param_needs_fix = (ble_conn_timeout < 200);
        // st=100 (1 秒) 未満だけを「切れやすい設定」として優先的に直す
        const bool param_dangerous = (ble_conn_timeout < 100);
        const bool resume_sealed =
            (!param_dangerous && last_resume_us != 0 &&
             (now_us - last_resume_us) < 60000000ULL);
        // 危険なときは 30 秒間隔を 5 秒に縮める (切れて繋がるを繰り返す間に出し切る)
        const uint64_t param_interval_us = param_dangerous ? 5000000ULL : 30000000ULL;
        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&
            !resume_sealed &&
            (now_us - last_param_req_us) >= param_interval_us) {"""),
    ("""                    if (is_pairing_mode || current_state == BLE_STATE_PAIRING) {
                        // Public / Static アドレス直結時の他スロット重複ガード (BL-17)""",
     """                    // 【2026-11-26】ユーザーが `bt` で電波 OFF にした直後に
                    // ホストが接続要求を出してくることがある。以前はそれを受け入れて
                    // CONNECTED に遷移し、OFF 指示が 2 秒で上書きされていた
                    // (実測: 09:53:41 `bt` OFF -> 09:53:44 CONNECTED)。
                    // radio_off_saved が立っている間は接続を拒否する
                    if (radio_off_saved && !is_pairing_mode) {
                        if (!bl17_reject_in_progress) {
                            printf("[BT] Rejecting connection: user turned radio OFF\\r\\n");
                            remote_log_eventf("RADIO-OFF-REJECT slot=%d peer=%s",
                                              current_slot + 1, current_peer_addr);
                            bl17_reject_in_progress = true;
                            gap_disconnect(con_handle);
                        }
                        break;
                    }

                    if (is_pairing_mode || current_state == BLE_STATE_PAIRING) {
                        // Public / Static アドレス直結時の他スロット重複ガード (BL-17)"""),
])


# --- 2026-11-27 (wake104): バックオフ予約タイマが接続後に発火して
#     HCI-RECYCLE が 8 秒周期で永久に回る問題を直す ---
# 切断時に「5 秒後に広告を出し直す」予約を入れるが、5 秒待たずにホストが
# 再接続してくることがある。タイマが残ったまま発火すると、接続中なのに
# adv_set(1) を呼んで「広告応答待ち」タイマを武装し、3 秒後に
# 「広告が出ない = チップが死んだ」と誤判定して HCI-RECYCLE を撃つ。
# リサイクルで接続が切れてまたバックオフが入るので永久に回る
# (2026-11-27 12:55:56 切断 -> 12:56:00 再接続 -> 12:56:01 SLOT-APPLY
#  -> 12:56:04 HCI-RECYCLE を 11 回)。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""            proact_pending_us = 0;
            hci_recycle_done = false;""",
     """            proact_pending_us = 0;
            hci_recycle_done = false;
            // 【2026-11-27】**バックオフの予約タイマを取り消す**。
            // 切断時に「5 秒後に広告を出し直す」予約を入れるが、その 5 秒を待たずに
            // ホストが再接続してくることがある。以前はタイマが残ったまま発火し、
            // 接続中なのに adv_set(1) を呼んで「広告の応答待ち」タイマを武装させ、
            // 3 秒後に「広告が出ない = チップが死んだ」と誤判定して HCI-RECYCLE を
            // 撃っていた (実測 2026-11-27 12:55:56 切断 -> 12:56:00 再接続 ->
            // 12:56:01 SLOT-APPLY -> 12:56:04 HCI-RECYCLE の 8 秒周期ループ 11 回)。
            // リサイクルすると接続が切れてまたバックオフが入るため、永久に回る。
            btstack_run_loop_remove_timer(&slot_transition_timer);
            slot_transition_target = -1;
            // バックオフ経路は slot_adv_block を false にしてから予約するので
            // 通常は既に解除済み。切替経路の取り消しと混ざっても詰まらないよう明示する
            slot_adv_block = false;"""),
])


# --- 2026-12-04 (wake105): 切断時にキー押下状態を捨てる ---
# rs=0x08 (タイムアウト) や rs=0x15 で切れた瞬間にキーを押していると key-up を
# 送れず、ホスト側が「押しっぱなし」と判断してキーリピートする。
# 実測 (12/04 朝): 「っっっっ…」の連打、Cmd+Tab の Tab 連打。
# さらに再接続時に押下レポートがキューに残っていて、RELEASE-ALL 直後に
# それがリプレイされて同じ症状が再発していた。キューとマウス状態を捨てる。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""static uint64_t last_mouse_pace_us = 0;
static uint8_t last_mouse_buttons = 0;
""", ""),
    ("""static bool is_pairing_mode = false;
static btstack_timer_source_t pairing_timeout_timer;""",
     """// マウスのペーシング状態。【2026-12-04】切断時にリセットするため前方で宣言する
static uint64_t last_mouse_pace_us = 0;
static uint8_t last_mouse_buttons = 0;

static bool is_pairing_mode = false;
static btstack_timer_source_t pairing_timeout_timer;"""),
    ("""            current_peer_addr[0] = '\\0';

            proact_pending_us = 0; // 切断完了 = チップは生きている (PROACT 監視を解除)""",
     """            current_peer_addr[0] = '\\0';

            // 【2026-12-04】**切断時にキー押下状態を捨てる**。
            // rs=0x08 (タイムアウト) や rs=0x15 で切れた瞬間にキーを押していると
            // key-up を送れず、ホスト側は「押しっぱなし」と判断してキーリピートする。
            // 実測: っっっっっ… の連打、Cmd+Tab の Tab 連打 (12/04 朝)。
            // 再接続時に押下レポートがキューに残っていると、RELEASE-ALL を送った
            // 直後にそれがリプレイされて同じ症状が再発する。両方捨てる
            reset_output_queue();
            last_mouse_pace_us = 0;
            last_mouse_buttons = 0;

            proact_pending_us = 0; // 切断完了 = チップは生きている (PROACT 監視を解除)"""),
])


# --- 2026-12-04 / 12-08 (wake106, wake109 で修正): st が短い接続の扱い ---
# Mac は接続時に ci=24 (30ms) / st=72 (720ms) を押し付けてくることがある
# (実測 12/04 に 17 回)。720ms は取りこぼし 8〜9 回で切れるため、WiFi が
# 荒れると rs=0x08 で落ちる。
#
# 【2026-12-08 修正】当初は「st が短ければ即切断して出し直す」(wake106) を
# 入れたが、これは wake107 の「要求 4 回で諦める」と競合した。接続のたびに
# param_req_count が 0 に戻るため 4 回に届かず、PARAM-GIVEUP が一度も発動せず、
# 2 秒ごとに切り直しては st=72 で繋がるループになった (実測 12/08 20:31:
# PARAM-SHORT 3 回 -> 広告停止。BT が復帰しない)。
#
# 即断を外し、要求を優先する。短くても繋いだまま 4 回要求し、それでも
# 直らなければ wake107 が切って出し直す。繋がったまま要求するので、
# 最悪でも「切れやすいが使える」状態に留まる。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""        // 【2026-11-20】接続直後の無条件パラメータ要求を廃止した。""",
     """        // 【2026-12-08】st が短い接続は**切り直さず、要求を優先する**。
        // (wake106 の即断は wake107 の 4 回諦めと競合したため撤去した)
        // 周期側の PARAM-REQ は 5 秒間隔なので、待たずに 1 回撃たせる
        // 【2026-12-09】st=200 (2 秒) は安全域なので撃たない (wake109 の判定を
        // 揃えた)。st=72 など 1 秒未満のときだけ即要求する
        if (ble_conn_timeout != 0 && ble_conn_timeout < 200) {
            remote_log_eventf("BT PARAM-SHORT ci=%u st=%u -> request",
                              (unsigned) ble_conn_interval,
                              (unsigned) ble_conn_timeout);
            param_req_force_now = true;
        }

        // 【2026-11-20】接続直後の無条件パラメータ要求を廃止した。"""),
    ("""static bool is_pairing_mode = false;""",
     """static volatile bool param_req_force_now = false;
static bool is_pairing_mode = false;"""),
    ("""        const uint64_t param_interval_us = param_dangerous ? 5000000ULL : 30000000ULL;
        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&
            !resume_sealed &&
            (now_us - last_param_req_us) >= param_interval_us) {""",
     """        const uint64_t param_interval_us = param_dangerous ? 5000000ULL : 30000000ULL;
        // 【2026-12-04】接続直後に st が短かった場合、周期を待たずに 1 回だけ撃つ
        const bool param_forced = param_req_force_now;
        param_req_force_now = false;
        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&
            !resume_sealed &&
            (param_forced || (now_us - last_param_req_us) >= param_interval_us)) {"""),
])


# --- 2026-12-06 (wake107): PARAM-REQ が効かない相手は切って出し直す ---
# Mac が ci=24 / st=72 を押し付け続けると、5 秒間隔で要求しても st=72 の
# まま変わらないことがある。実測 12/05 23:59〜00:02 では PARAM-REQ が
# n=66 まで撃たれ、その間 ok が 174576 のまま 46 分間まったく送信できず
# (tx=2760192ms)、BLE STALL を 596 回出し続けた。
# HCI コマンドを消費するだけでリンクは切れやすいままなので、
# 4 回効かなければ切って出し直す。次の接続で st=400 が付く可能性がある。
patch(WT + '/firmware/src/ble_hid.cc', [
    ("""        // 【2026-12-04】接続直後に st が短かった場合、周期を待たずに 1 回だけ撃つ
        const bool param_forced = param_req_force_now;
        param_req_force_now = false;
        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&
            !resume_sealed &&
            (param_forced || (now_us - last_param_req_us) >= param_interval_us)) {""",
     """        // 【2026-12-04】接続直後に st が短かった場合、周期を待たずに 1 回だけ撃つ
        const bool param_forced = param_req_force_now;
        param_req_force_now = false;
        // 【2026-12-06】**要求が 4 回効かなければ切って出し直す**。
        // Mac が ci=24 / st=72 を押し付け続けると、5 秒間隔で要求しても
        // st=72 のまま変わらないことがある (実測 12/05 23:14: 4 回要求しても
        // 更新されず、以降 n=6.. まで撃ち続けた)。
        // さらに 12/05 23:59〜00:02 では n=66 まで撃たれ、その間 ok が
        // 174576 のまま 46 分間まったく送信できず BLE STALL を 596 回出した。
        // 要求を撃ち続けても HCI コマンドを消費するだけでリンクは切れやすいまま。
        // ここで切れば次の接続で st=400 が付く可能性がある
        if (param_dangerous && param_req_count >= 4) {
            remote_log_eventf("BT PARAM-GIVEUP n=%u st=%u -> reconnect",
                              (unsigned) param_req_count,
                              (unsigned) ble_conn_timeout);
            param_req_count = 0;
            gap_disconnect(con_handle);
            return;
        }
        if (BLE_PARAM_REQ_ENABLE && connected_now && param_needs_fix &&
            !resume_sealed &&
            (param_forced || (now_us - last_param_req_us) >= param_interval_us)) {"""),
])


# --- 2026-12-06 (wake108): `wifi on|off` で Wi-Fi ログを実行時に止める ---
# モバイルバッテリー運用で「ログを切ると何 mA 減るか」を測るため、
# また低負荷カットを避けたいときに Wi-Fi を降りられるようにする。
# off では wifi_task が何もしないので Wi-Fi は沈黙する (リングバッファは溜まる)。
patch(WT + '/firmware/src/remote_log.cc', [
    ("""enum {
    WIFI_IDLE,       // 設定なし or 初期化待ち
    WIFI_CONNECTING, // 接続試行中
    WIFI_JOINED,     // IP 取得済み・UDP 送信可能
};""",
     """enum {
    WIFI_IDLE,       // 設定なし or 初期化待ち
    WIFI_CONNECTING, // 接続試行中
    WIFI_JOINED,     // IP 取得済み・UDP 送信可能
    // 【2026-12-06】ユーザーが `wifi off` で明示的に止めた状態。
    // 消費電流を測るため、またバッテリー運用でログを切りたいとき用。
    // IDLE と違い、自動で再接続しない (resume するまで完全停止)
    WIFI_USER_OFF,
};"""),
    ("""        case WIFI_IDLE: return "IDLE";
        case WIFI_CONNECTING: return "CONN";
        case WIFI_JOINED: return "JOIN";""",
     """        case WIFI_IDLE: return "IDLE";
        case WIFI_CONNECTING: return "CONN";
        case WIFI_JOINED: return "JOIN";
        case WIFI_USER_OFF: return "OFF";"""),
    ("""    if (RLOG_WIFI_SSID[0] == '\\0') {
        return; // 設定なし → 完全惰性
    }""",
     """    if (RLOG_WIFI_SSID[0] == '\\0') {
        return; // 設定なし → 完全惰性
    }

    // 【2026-12-06】ユーザーが `wifi off` で止めている間は何もしない。
    // リングバッファは溜まり続けるが、送信しないので Wi-Fi は沈黙する
    if (wifi_state == WIFI_USER_OFF) {
        return;
    }"""),
    ("""void remote_log_task(void) {""",
     """// 【2026-12-06】ユーザーによる Wi-Fi ログの ON/OFF。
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

void remote_log_task(void) {"""),
])

patch(WT + '/firmware/src/remote_log.h', [
    ("""#include <stdint.h>

#ifndef ENABLE_REMOTE_LOG""",
     """#include <stdint.h>
#include <stdbool.h> // 【2026-12-06】remote_log_set_enabled の戻り値用

#ifndef ENABLE_REMOTE_LOG"""),
    ("""uint32_t remote_log_tx_age_ms(void);
int remote_log_last_rssi(void);
uint32_t remote_log_heap_used(void);
int remote_log_chip_temp_c(void);""",
     """uint32_t remote_log_tx_age_ms(void);
int remote_log_last_rssi(void);
uint32_t remote_log_heap_used(void);
int remote_log_chip_temp_c(void);
// 【2026-12-06】Wi-Fi ログの ON/OFF (ホットキー `wifi on|off` から呼ぶ)。
// off で Wi-Fi を降りて消費電流が下がる。リングバッファは溜まるが送らない。
// 戻り値は操作後の有効状態
bool remote_log_set_enabled(bool enable);
bool remote_log_is_enabled(void);"""),
    ("""static inline int remote_log_chip_temp_c(void) { return 0; }
#endif""",
     """static inline int remote_log_chip_temp_c(void) { return 0; }
// 【2026-12-06】Wi-Fi ログの ON/OFF (ENABLE_REMOTE_LOG=0 では常に「無効」)
static inline bool remote_log_set_enabled(bool enable) { (void)enable; return false; }
static inline bool remote_log_is_enabled(void) { return false; }
#endif"""),
])

patch(WT + '/firmware/src/ble_hid.cc', [
    ("""    // bt / bt toggle : カレントスロットの電波 ON/OFF をトグル""",
     """    // wifi [on|off] : Wi-Fi リモートログの ON/OFF
    // 引数なしは現在値を表示。off にすると Wi-Fi を降りて消費電流が下がる。
    // モバイルバッテリー運用で低負荷カットを避けたいとき、逆に「ログを切ると
    // 何 mA 減るか」を測りたいときに使う
    if (strncmp(cmd, "wifi", 4) == 0) {
        const char* arg = cmd + 4;
        if (arg[0] == '\\0') {
            const bool on = remote_log_is_enabled();
            oled_show_toast(on ? "WiFi log: ON" : "WiFi log: OFF", 2500);
            remote_log_eventf("HOTKEY wifi show on=%d", on ? 1 : 0);
            return true;
        }
        if (strcmp(arg, "on") == 0) {
            remote_log_set_enabled(true);
            oled_show_toast("WiFi log: ON", 2500);
            return true;
        }
        if (strcmp(arg, "off") == 0) {
            // 先にログを出してから止める (止めた後はイベントが届かない)
            remote_log_eventf("HOTKEY wifi off");
            remote_log_set_enabled(false);
            oled_show_toast("WiFi log: OFF", 2500);
            return true;
        }
        oled_show_toast("wifi | wifi on|off", 2000);
        return false;
    }

    // bt / bt toggle : カレントスロットの電波 ON/OFF をトグル"""),
])


# --- 生成物の自己検算 (2026-11-01 追加) ---
REQUIRED_MARKERS = [
    ('firmware/src/ble_hid.cc', 'health_acl_run < 0xFFFF'),
    ('firmware/src/ble_hid.cc', 'BT CREDIT-STALL start (storm'),
    ('firmware/src/ble_hid.cc', 'BT NORESTORE'),
    ('firmware/src/ble_hid.cc', 'BT ADV-VERIFY armed'),
    ('firmware/src/ble_hid.cc', 'BT CTRL-DEAD'),
    ('firmware/src/ble_hid.cc', 'last_resume_us'),
    ('firmware/src/ble_hid.cc', 'BT LAT-HIGH'),
    ('firmware/src/ble_hid.cc', 'BT CANSEND-PROACT'),
    ('firmware/src/ble_hid.cc', 'hci_idle=%ums'),
    ('firmware/src/ble_hid.cc', 'cp_last_change_us'),
    ('firmware/src/ble_hid.cc', 'proact_pending_us'),
    ('firmware/src/ble_hid.cc', 'BT HCI-RECYCLE'),
    ('firmware/src/ble_hid.cc', 'BT DEAD-SNAP'),
    ('firmware/src/ble_hid.cc', 'BT AUTO-REBOOT'),
    ('firmware/src/ble_hid.cc', 'BT FLASH-WRITE'),
    ('firmware/src/ble_hid.cc', 'BT STALL-EMU'),
    ('firmware/src/ble_hid.cc', 'BT CMD-COLLIDE'),
    ('firmware/src/ble_hid.cc', 'BT REPRO n=%u'),
    ('firmware/src/ble_hid.cc', 'ボンド消去直後など'),
    ('firmware/src/remote_log.cc', 'USB DEV %s'),
    ('firmware/src/remote_log.cc', 'clat=%u st=%u'),
    ('firmware/src/remote_log.cc', 'remote_log_tx_age_ms'),
    ('firmware/src/remote_log.cc', 'remote_log_heap_used'),
    ('firmware/src/remote_log.cc', 'bl43_flowctl=off'),
    ('firmware/src/remote_log.cc', 'temp=%d ccmd=%d'),
    ('firmware/src/main.cc', 'USB DEV re-attach'),
    ('firmware/src/remapper.cc', 'キーが押しっぱなし'),
    ('firmware/src/remapper.cc', 'last_real_ingest_us = 0'),
    ('firmware/src/ble_hid.cc', 'REPRO_FLOOD_IDLE_MS'),
    ('firmware/src/ble_hid.cc', 'flood_idle'),
    ('firmware/src/ble_hid.cc', 'bool ble_hid_send_report'),
    ('firmware/src/ble_hid.cc', 'return status == ERROR_CODE_SUCCESS'),
    ('firmware/src/remapper_single.cc', 'last_real_ingest_us = time_us_64'),
    ('firmware/src/ble_hid.cc', 'health_ble_rssi'),
    ('firmware/src/ble_hid.cc', 'GAP_EVENT_RSSI_MEASUREMENT'),
    ('firmware/src/ble_hid.cc', 'health_last_hci_event'),
    ('firmware/src/ble_hid.cc', 'BLE_PARAM_REQ_ENABLE'),
    ('firmware/src/remote_log.cc', 'brssi=%d/%d/%d hev=0x%02X hcir=%u'),
    ('firmware/src/remote_log.cc', 'dense_before'),
    ('firmware/src/remote_log.cc', 'param_req=off'),
    ('firmware/CMakeLists.txt', 'BLE_PARAM_REQ_DISABLE'),
    ('firmware/src/ble_hid.cc', 'BT PARAM-INIT'),
    ('firmware/src/ble_hid.cc', 'param_needs_fix'),
    ('firmware/src/ble_hid.cc', 'ble_conn_interval = 0'),
    ('firmware/src/ble_hid.cc', 'hci_dump_ev_ring'),
    ('firmware/src/ble_hid.cc', 'HCI-EV%u %s'),
    ('firmware/src/ble_hid.cc', 'BT RADIO-OFF'),
    ('firmware/src/ble_hid.cc', 'ble_hid_reset_cp_gap'),
    ('firmware/src/remote_log.cc', 'cpg=%u/%u/%u'),
    ('firmware/src/ble_hid.cc', 'ble_hid_reset_rssi_range'),
    ('firmware/src/remote_log.cc', 'brssi=%d/%d/%d'),
    ('firmware/src/remote_log.cc', 'RESET por=%u'),
    ('firmware/src/ble_hid.cc', 'BT PARAM-ONCONNECT'),
    ('firmware/src/ble_hid.cc', 'health_reconn_60s'),
    ('firmware/src/remote_log.cc', 'reconn=%u'),
    ('firmware/src/ble_hid.cc', 'BT BACKOFF n=%u'),
    ('firmware/src/ble_hid.cc', 'BLE_SLOT_MARGIN_MS'),
    ('firmware/src/ble_hid.cc', 'switch_pending && !pending_toggle_off'),
    ('firmware/src/ble_hid.cc', 'BLE_RECONN_TIMEOUT_MS'),
    ('firmware/src/ble_hid.cc', 'ms=%u'),
    ('firmware/src/ble_hid.cc', '(int) (BLE_RECONN_TIMEOUT_MS / 1000)'),
    ('firmware/src/ble_hid.cc', 'slot_adv_block'),
    ('firmware/src/ble_hid.cc', 'was_enable_req'),
    ('firmware/src/ble_hid.cc', 'adv_force_rearm'),
    ('firmware/src/ble_hid.cc', 'CMDSTATUS-NOCRED'),
    ('firmware/src/ble_hid.cc', 'BT CMDCOUNT advE=%u'),
    ('firmware/src/ble_hid.cc', 'out->cmd_nocredit = cmdstatus_nocredit'),
    ('firmware/src/remote_log.cc', 'hcmd=%u/%u/%u/%u/%u/%u/%u/%u/%u/%u nocred=%u'),
    ('firmware/src/ble_hid.cc', 'hci_cmd_read_rssi'),
    ('firmware/src/remapper.cc', 'void reset_output_queue(void)'),
    ('firmware/src/ble_hid.cc', 'reset_output_queue();'),
    ('firmware/src/main.cc', 'void usb_clear_all_reports(void)'),
    ('firmware/src/ble_hid.cc', 'usb_clear_all_reports();'),
    ('firmware/src/ble_hid.cc', 'HOTKEY_PREFIX_RELEASE_US'),
    ('firmware/src/ble_hid.cc', 'HOTKEY exec buf=%s cmd=%s'),
    ('firmware/src/ble_hid.cc', 'ble_switch_slot_locked(slot);'),
    ('firmware/src/ble_hid.cc', 'ble_hid_transform_mouse_report'),
    ('firmware/src/ble_hid.cc', 'ble_hid_transform_mouse_report'),
    ('firmware/src/ble_hid.cc', 'slot_os[current_slot] == \'W\''),
    ('firmware/src/oled.cc', 'ui_hotkey_active'),
    ('firmware/src/oled.cc', '"$ %-15.15s (%ds)"'),
    ('firmware/src/ble_hid.h', 'cmd_adv_enable'),
    ('firmware/src/ble_hid.cc', '0→1 の実遷移'),
    ('firmware/src/ble_hid.cc', 'SLOT-ADV-BLOCK st=%d'),
    ('firmware/src/ble_hid.cc', 'proact_pending_us = 0; // 切断完了'),
    ('firmware/src/remote_log.cc', 'bof=%u'),
    ('firmware/src/ble_hid.cc', 'saved_bonded_mask_cache'),
    ('firmware/src/ble_hid.cc', 'saved_slot_peers_valid'),
    # 2026-11-24 (wake100): スロット 8 拡張
    ('firmware/src/btstack_config.h', '#define NVM_NUM_DEVICE_DB_ENTRIES   8'),
    ('firmware/src/btstack_config.h', '#define MAX_NR_WHITELIST_ENTRIES 8'),
    ('firmware/src/ble_hid.h', '#define BLE_MAX_SLOTS 8'),
    ('firmware/src/ble_hid.cc', 'BLE_MAX_SLOTS must match NVM_NUM_DEVICE_DB_ENTRIES'),
    ('firmware/src/ble_hid.cc', 'static char slot_os[MAX_SLOTS];'),
    ('firmware/src/ble_hid.cc', 'static int hk_digit_to_slot(char c)'),
    ('firmware/src/ble_hid.cc', 'clear 1-8 / all'),
    ('firmware/src/oled.cc', 'ui_slot_bonded[BLE_MAX_SLOTS]'),
    ('firmware/src/oled.cc', 'Line2 に 5-8'),
    ('firmware/src/oled.cc', 'line3_is_peer'),
    ('firmware/src/ble_hid.cc', '#define LEGACY_SLOT_COUNT 4'),
    ('firmware/src/ble_hid.cc', 'Migrated slot_peers from 4-slot layout'),
    ('firmware/src/ble_hid.cc', 'Migrated slot_os from 4-slot layout'),
    # 2026-11-26 (wake103): rs=0x08 連鎖と bt OFF の上書き
    ('firmware/src/ble_hid.cc', 'const bool param_dangerous'),
    ('firmware/src/ble_hid.cc', 'resume_sealed'),
    ('firmware/src/ble_hid.cc', 'RADIO-OFF-REJECT'),
    # 2026-11-27 (wake104): バックオフ予約タイマの取り消し
    ('firmware/src/ble_hid.cc', 'バックオフの予約タイマを取り消す'),
    # 2026-12-04 (wake105): 切断時のキー状態破棄
    ('firmware/src/ble_hid.cc', '切断時にキー押下状態を捨てる'),
    # 2026-12-08 (wake109): st が短い接続は要求を優先 (即断を撤去)
    ('firmware/src/ble_hid.cc', 'BT PARAM-SHORT'),
    ('firmware/src/ble_hid.cc', 'param_req_force_now'),
    # 2026-12-06 (wake107): PARAM-REQ の諦め
    ('firmware/src/ble_hid.cc', 'BT PARAM-GIVEUP'),
    # 2026-12-06 (wake108): wifi on|off
    ('firmware/src/remote_log.cc', 'WIFI_USER_OFF'),
    ('firmware/src/remote_log.cc', 'WIFI USER-OFF'),
    ('firmware/src/ble_hid.cc', 'HOTKEY wifi off'),
]
for _rel, _needle in REQUIRED_MARKERS:
    _txt = open(WT + '/' + _rel).read()
    assert _txt.count(_needle) >= 1, ('MARKER MISSING', _rel, _needle)
print('self-check ok: %d markers' % len(REQUIRED_MARKERS))

print("patched:", WT)
