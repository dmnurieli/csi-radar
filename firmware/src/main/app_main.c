/*
 * CSI body-radar firmware for the Flipper Zero Wi-Fi Dev Board (ESP32-S2).
 *
 * Standalone SoftAP mode, derived from the CSI receive/print path in
 * espressif/esp-csi examples/get-started/csi_recv_router (Apache-2.0 /
 * Public Domain) and the SoftAP bring-up style of examples/get-started/csi_recv.
 *
 * This board never joins another network and has no internet. It starts
 * its own AP (SSID CSI-RADAR). CSI is measured on packets received from a
 * client that joins that AP (a phone is easiest). The firmware pings the
 * client ~100 times a second so there is a steady stream to sense against,
 * and prints CSI_DATA CSV over USB CDC.
 *
 * Honest limit: a single ESP32 cannot generate useful environmental CSI
 * by talking to itself. CSI is computed on a received packet whose radio
 * path went through the air. An APSTA self-loop stays on-chip (and the
 * ESP32 cannot connect its own STA to its own AP anyway). The official
 * csi_send / csi_recv pair needs two ESP32s. The one-board standalone
 * path is: this SoftAP + any second radio (phone, laptop, or another ESP)
 * joined to CSI-RADAR.
 */
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <ctype.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"

#include "nvs_flash.h"

#include "esp_mac.h"
#include "esp_log.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_event.h"

#include "lwip/inet.h"
#include "lwip/netdb.h"
#include "lwip/sockets.h"
#include "ping/ping_sock.h"

#define CONFIG_SEND_FREQUENCY  100
#define AP_SSID                "CSI-RADAR"
#define AP_PASS                "csiradar1"
#define AP_CHANNEL             11
#define AP_MAX_STA             4
#define MAC_MAX                AP_MAX_STA

static const char *TAG = "csi_radar";

static bool s_csi_started;
static int s_csi_count;
static int s_sta_count;
static uint8_t s_sta_macs[MAC_MAX][6];
static esp_ip4_addr_t s_sta_ips[MAC_MAX];
static int s_sta_have_ip[MAC_MAX];
static esp_ping_handle_t s_ping;
static portMUX_TYPE s_sta_lock = portMUX_INITIALIZER_UNLOCKED;

/* ---------- station table ---------- */

static int sta_find_mac(const uint8_t mac[6])
{
    for (int i = 0; i < s_sta_count; i++) {
        if (memcmp(s_sta_macs[i], mac, 6) == 0) {
            return i;
        }
    }
    return -1;
}

static bool sta_mac_known(const uint8_t mac[6])
{
    bool known = false;
    portENTER_CRITICAL(&s_sta_lock);
    known = sta_find_mac(mac) >= 0;
    portEXIT_CRITICAL(&s_sta_lock);
    return known;
}

static void sta_add(const uint8_t mac[6])
{
    portENTER_CRITICAL(&s_sta_lock);
    if (sta_find_mac(mac) < 0 && s_sta_count < MAC_MAX) {
        memcpy(s_sta_macs[s_sta_count], mac, 6);
        memset(&s_sta_ips[s_sta_count], 0, sizeof(s_sta_ips[s_sta_count]));
        s_sta_have_ip[s_sta_count] = 0;
        s_sta_count++;
    }
    portEXIT_CRITICAL(&s_sta_lock);
}

static void sta_set_ip(const uint8_t mac[6], esp_ip4_addr_t ip)
{
    portENTER_CRITICAL(&s_sta_lock);
    int i = sta_find_mac(mac);
    if (i < 0 && s_sta_count < MAC_MAX) {
        memcpy(s_sta_macs[s_sta_count], mac, 6);
        i = s_sta_count++;
    }
    if (i >= 0) {
        s_sta_ips[i] = ip;
        s_sta_have_ip[i] = 1;
    }
    portEXIT_CRITICAL(&s_sta_lock);
}

static void sta_remove(const uint8_t mac[6])
{
    portENTER_CRITICAL(&s_sta_lock);
    int i = sta_find_mac(mac);
    if (i >= 0) {
        int last = s_sta_count - 1;
        if (i != last) {
            memcpy(s_sta_macs[i], s_sta_macs[last], 6);
            s_sta_ips[i] = s_sta_ips[last];
            s_sta_have_ip[i] = s_sta_have_ip[last];
        }
        s_sta_count--;
    }
    portEXIT_CRITICAL(&s_sta_lock);
}

static bool sta_latest_ip(esp_ip4_addr_t *ip)
{
    bool ok = false;
    portENTER_CRITICAL(&s_sta_lock);
    for (int i = s_sta_count - 1; i >= 0; i--) {
        if (s_sta_have_ip[i]) {
            *ip = s_sta_ips[i];
            ok = true;
            break;
        }
    }
    portEXIT_CRITICAL(&s_sta_lock);
    return ok;
}

/* ---------- CSI callback: same CSV as the previous STA build ---------- */

static void wifi_csi_rx_cb(void *ctx, wifi_csi_info_t *info)
{
    (void)ctx;
    if (!info || !info->buf) {
        return;
    }
    /* Only CSI from a client joined to our SoftAP — not neighboring APs. */
    if (!sta_mac_known(info->mac)) {
        return;
    }

    const wifi_pkt_rx_ctrl_t *rx_ctrl = &info->rx_ctrl;
    static int s_count = 0;

    if (!s_count) {
        ESP_LOGI(TAG, "================ CSI RECV ================");
        printf("type,id,mac,rssi,rate,sig_mode,mcs,bandwidth,smoothing,not_sounding,aggregation,stbc,fec_coding,sgi,noise_floor,ampdu_cnt,channel,secondary_channel,local_timestamp,ant,sig_len,rx_format,len,first_word,data\n");
    }

    printf("CSI_DATA,%d," MACSTR ",%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d,%d",
           s_count, MAC2STR(info->mac), rx_ctrl->rssi, rx_ctrl->rate, rx_ctrl->sig_mode,
           rx_ctrl->mcs, rx_ctrl->cwb, rx_ctrl->smoothing, rx_ctrl->not_sounding,
           rx_ctrl->aggregation, rx_ctrl->stbc, rx_ctrl->fec_coding, rx_ctrl->sgi,
           rx_ctrl->noise_floor, rx_ctrl->ampdu_cnt, rx_ctrl->channel, rx_ctrl->secondary_channel,
           rx_ctrl->timestamp, rx_ctrl->ant, rx_ctrl->sig_len, rx_ctrl->sig_mode);

    printf(",%d,%d,\"[%d", info->len, info->first_word_invalid, (int)info->buf[0]);
    for (int i = 1; i < info->len; i++) {
        printf(",%d", (int)info->buf[i]);
    }
    printf("]\"\n");
    fflush(stdout);
    s_count++;
    s_csi_count = s_count;
}

static void wifi_csi_start(void)
{
    /* LLTF only — same layout as the previous build / upstream router example. */
    wifi_csi_config_t csi_config = {
        .lltf_en           = true,
        .htltf_en          = false,
        .stbc_htltf2_en    = false,
        .ltf_merge_en      = true,
        .channel_filter_en = true,
        .manu_scale        = true,
        .shift             = true,
    };

    if (!s_csi_started) {
        ESP_ERROR_CHECK(esp_wifi_set_csi_config(&csi_config));
        ESP_ERROR_CHECK(esp_wifi_set_csi_rx_cb(wifi_csi_rx_cb, NULL));
        ESP_ERROR_CHECK(esp_wifi_set_csi(true));
        s_csi_started = true;
        ESP_LOGI(TAG, "CSI enabled on SoftAP");
    }
}

/* ---------- ping the joined client (not a home gateway) ---------- */

static void ping_stop(void)
{
    if (!s_ping) {
        return;
    }
    esp_ping_stop(s_ping);
    esp_ping_delete_session(s_ping);
    s_ping = NULL;
}

static void ping_client_start(void)
{
    ping_stop();

    esp_ip4_addr_t ip;
    if (!sta_latest_ip(&ip)) {
        ESP_LOGW(TAG, "no client IP to ping yet");
        return;
    }

    esp_ping_config_t ping_config = ESP_PING_DEFAULT_CONFIG();
    ping_config.count           = 0; /* run forever */
    ping_config.interval_ms     = 1000 / CONFIG_SEND_FREQUENCY;
    ping_config.task_stack_size = 3072;
    ping_config.data_size       = 1;
    ping_config.target_addr.u_addr.ip4.addr = ip.addr;
    ping_config.target_addr.type = ESP_IPADDR_TYPE_V4;

    esp_ping_callbacks_t cbs = {0};
    ESP_ERROR_CHECK(esp_ping_new_session(&ping_config, &cbs, &s_ping));
    ESP_ERROR_CHECK(esp_ping_start(s_ping));
    ESP_LOGI(TAG, "pinging client " IPSTR " at %d Hz", IP2STR(&ip), CONFIG_SEND_FREQUENCY);
    printf("STATUS pinging " IPSTR " at %d Hz\n", IP2STR(&ip), CONFIG_SEND_FREQUENCY);
    fflush(stdout);
}

/* ---------- SoftAP ---------- */

static void wifi_event_handler(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_AP_START) {
        ESP_LOGI(TAG, "SoftAP started SSID=%s channel=%d", AP_SSID, AP_CHANNEL);
        wifi_csi_start();
        printf("STATUS ap_started ssid=%s password=%s channel=%d ip=192.168.4.1\n",
               AP_SSID, AP_PASS, AP_CHANNEL);
        fflush(stdout);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STACONNECTED) {
        wifi_event_ap_staconnected_t *ev = (wifi_event_ap_staconnected_t *)data;
        sta_add(ev->mac);
        ESP_LOGI(TAG, "client joined " MACSTR " aid=%d", MAC2STR(ev->mac), ev->aid);
        printf("STATUS client_joined " MACSTR "\n", MAC2STR(ev->mac));
        fflush(stdout);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_AP_STADISCONNECTED) {
        wifi_event_ap_stadisconnected_t *ev = (wifi_event_ap_stadisconnected_t *)data;
        sta_remove(ev->mac);
        ESP_LOGI(TAG, "client left " MACSTR, MAC2STR(ev->mac));
        printf("STATUS client_left " MACSTR " sta_count=%d\n", MAC2STR(ev->mac), s_sta_count);
        fflush(stdout);
        if (s_sta_count == 0) {
            ping_stop();
        } else {
            ping_client_start();
        }
    } else if (base == IP_EVENT && id == IP_EVENT_AP_STAIPASSIGNED) {
        ip_event_ap_staipassigned_t *ev = (ip_event_ap_staipassigned_t *)data;
        sta_set_ip(ev->mac, ev->ip);
        ESP_LOGI(TAG, "client " MACSTR " got ip " IPSTR, MAC2STR(ev->mac), IP2STR(&ev->ip));
        printf("STATUS client_ip " MACSTR " " IPSTR "\n", MAC2STR(ev->mac), IP2STR(&ev->ip));
        fflush(stdout);
        ping_client_start();
    }
}

static void softap_start(void)
{
    esp_netif_t *ap_netif = esp_netif_create_default_wifi_ap();
    if (!ap_netif) {
        ESP_LOGE(TAG, "failed to create default SoftAP netif");
        abort();
    }

    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                                        wifi_event_handler, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(IP_EVENT, IP_EVENT_AP_STAIPASSIGNED,
                                                        wifi_event_handler, NULL, NULL));

    wifi_config_t cfg = {0};
    memcpy((char *)cfg.ap.ssid, AP_SSID, sizeof(AP_SSID));
    memcpy((char *)cfg.ap.password, AP_PASS, sizeof(AP_PASS));
    cfg.ap.ssid_len = (uint8_t)strlen(AP_SSID);
    cfg.ap.channel = AP_CHANNEL;
    cfg.ap.authmode = WIFI_AUTH_WPA2_PSK;
    cfg.ap.max_connection = AP_MAX_STA;
    cfg.ap.beacon_interval = 100;
    cfg.ap.ssid_hidden = 0;

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_AP));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &cfg));
    ESP_ERROR_CHECK(esp_wifi_set_bandwidth(WIFI_IF_AP, WIFI_BW_HT20));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE)); /* keep the radio awake for steady CSI */
    ESP_ERROR_CHECK(esp_wifi_start());
}

static void print_help(void)
{
    printf("=== CSI body-radar standalone (ESP32-S2 USB-CDC) ===\n");
    printf("SoftAP SSID=%s  password=%s  channel=%d  ip=192.168.4.1\n",
           AP_SSID, AP_PASS, AP_CHANNEL);
    printf("This board never joins another network and has no internet.\n");
    printf("Join %s from a phone (easiest) or a laptop, then run the host viewer.\n", AP_SSID);
    printf("Commands:\n");
    printf("  STATUS    SoftAP / client / CSI packet count\n");
    printf("  HELP      this text\n");
    fflush(stdout);
}

static void print_status(void)
{
    uint8_t macs[MAC_MAX][6];
    esp_ip4_addr_t ips[MAC_MAX];
    int have_ip[MAC_MAX];
    int n;
    portENTER_CRITICAL(&s_sta_lock);
    n = s_sta_count;
    memcpy(macs, s_sta_macs, sizeof(macs));
    memcpy(ips, s_sta_ips, sizeof(ips));
    memcpy(have_ip, s_sta_have_ip, sizeof(have_ip));
    portEXIT_CRITICAL(&s_sta_lock);

    printf("STATUS mode=softap ssid=%s channel=%d clients=%d csi_packets=%d ping=%s\n",
           AP_SSID, AP_CHANNEL, n, s_csi_count, s_ping ? "yes" : "no");
    for (int i = 0; i < n; i++) {
        if (have_ip[i]) {
            printf("STATUS client[%d] " MACSTR " " IPSTR "\n", i, MAC2STR(macs[i]), IP2STR(&ips[i]));
        } else {
            printf("STATUS client[%d] " MACSTR " (no ip yet)\n", i, MAC2STR(macs[i]));
        }
    }
    fflush(stdout);
}

static void stdin_task(void *arg)
{
    (void)arg;
    char line[192];
    setvbuf(stdin, NULL, _IONBF, 0);
    for (;;) {
        if (!fgets(line, sizeof(line), stdin)) {
            vTaskDelay(pdMS_TO_TICKS(100));
            continue;
        }
        char *nl = strpbrk(line, "\r\n");
        if (nl) {
            *nl = 0;
        }
        if (line[0] == 0) {
            continue;
        }
        if (strcasecmp(line, "HELP") == 0 || strcmp(line, "?") == 0) {
            print_help();
            continue;
        }
        if (strcasecmp(line, "STATUS") == 0) {
            print_status();
            continue;
        }
        if (strncasecmp(line, "WIFI", 4) == 0) {
            printf("STATUS no WIFI command in standalone mode — this board never joins another network.\n");
            printf("STATUS join this board's SoftAP instead: SSID=%s password=%s\n", AP_SSID, AP_PASS);
            fflush(stdout);
            continue;
        }
        printf("STATUS unknown command (try HELP)\n");
        fflush(stdout);
    }
}

void app_main(void)
{
    setvbuf(stdout, NULL, _IONBF, 0);

    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    print_help();
    xTaskCreate(stdin_task, "stdin", 4096, NULL, 5, NULL);
    softap_start();
}
