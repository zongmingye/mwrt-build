/* SPDX-License-Identifier: GPL-3.0-or-later
 * u60-stk-cat.c - Qualcomm QMI_CAT (Service 10) USAT/STK Daemon for U60 Pro (SDX75)
 *
 * Enables China Mobile Super SIM Quick Confirm (SIM 快捷确认) & SIM Shield (SIM 盾)
 * proactive commands (DISPLAY TEXT / GET INKEY / GET INPUT / SELECT ITEM) over AF_QIPCRTR,
 * decodes 3GPP TS 31.111 BER-TLV + UCS2 (0x80/0x81/0x82) to UTF-8, and bridges UI prompts
 * via Unix domain socket /tmp/u60-stk-cat.sock (zero password disk logging).
 */

#define _GNU_SOURCE
#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/qrtr.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define SERVICE_CAT 10
#define MODEM_NODE  3

#define QMI_CAT_SET_EVENT_REPORT     0x0001
#define QMI_CAT_EVENT_REPORT_IND     0x0001
#define QMI_CAT_SEND_TR              0x0021
#define QMI_CAT_SEND_ENVELOPE_CMD    0x0022
#define QMI_CAT_GET_CACHED_CMD       0x0024
#define QMI_CAT_GET_CONFIGURATION    0x002A
#define QMI_CAT_SET_CONFIGURATION    0x002B

/* Event report mask bits (QMI_CAT_SET_EVENT_REPORT TLV 0x10) */
#define CAT_EVT_DISPLAY_TEXT       (1u << 0)
#define CAT_EVT_GET_INKEY          (1u << 1)
#define CAT_EVT_GET_INPUT          (1u << 2)
#define CAT_EVT_SETUP_MENU         (1u << 3)
#define CAT_EVT_SELECT_ITEM        (1u << 4)
#define CAT_EVT_SEND_SMS           (1u << 5)
#define CAT_EVT_END_PROACTIVE      (1u << 10)
#define CAT_EVT_PLAY_TONE          (1u << 11)
#define CAT_EVT_PROVIDE_LOCAL_LANG (1u << 17) /* 0x00020000 */
#define CAT_EVT_BIP_EVENTS         (1u << 18) /* 0x00040000 */
#define CAT_EVT_BROWSER_TERM       (1u << 19) /* 0x00080000 */
#define CAT_EVT_PROVIDE_LOCAL_TIME (1u << 20) /* 0x00100000 */

#define STK_SOCK_PATH "/tmp/u60-stk-cat.sock"
#define STK_MENU_JSON "/tmp/u60-stk-menu.json"
#define STK_LOG_PATH  "/tmp/u60-stk-cat.log"
#define STK_LOG_MAX   (128 * 1024)

/* 3GPP TS 31.111 Proactive Command Types */
#define STK_CMD_PLAY_TONE          0x20
#define STK_CMD_DISPLAY_TEXT       0x21
#define STK_CMD_GET_INKEY          0x22
#define STK_CMD_GET_INPUT          0x23
#define STK_CMD_SELECT_ITEM        0x24
#define STK_CMD_SETUP_MENU         0x25
#define STK_CMD_PROVIDE_LOCAL_INFO 0x26

/* 3GPP TS 31.111 General Result Codes */
#define STK_RES_OK              0x00
#define STK_RES_USER_TERMINATED 0x10
#define STK_RES_USER_BACK       0x11
#define STK_RES_NO_RESPONSE     0x12
#define STK_RES_BEYOND_CAP      0x30

static volatile sig_atomic_t g_stop = 0;
static bool g_verbose = false;
static bool g_interactive = false;
static uint32_t g_mask_override = 0;

static void stk_log(const char *fmt, ...) {
    char msg[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt, ap);
    va_end(ap);

    fputs(msg, stderr);
    fflush(stderr);

    struct stat st;
    int flags = O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC;
    if (stat(STK_LOG_PATH, &st) == 0 && st.st_size >= STK_LOG_MAX) {
        flags = O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC;
    }
    int fd = open(STK_LOG_PATH, flags, 0600);
    if (fd < 0) return;

    time_t now = time(NULL);
    struct tm lt;
    localtime_r(&now, &lt);
    char hdr[32];
    int hlen = snprintf(hdr, sizeof(hdr), "[%04d-%02d-%02d %02d:%02d:%02d] ",
                        lt.tm_year + 1900, lt.tm_mon + 1, lt.tm_mday,
                        lt.tm_hour, lt.tm_min, lt.tm_sec);
    if (hlen > 0) (void)write(fd, hdr, (size_t)hlen);
    (void)write(fd, msg, strlen(msg));
    close(fd);
}

static void on_sig(int sig) {
    (void)sig;
    g_stop = 1;
}

static inline uint16_t le16(const uint8_t *p) {
    return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}
static inline uint32_t le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static inline void put16(uint8_t *p, uint16_t x) {
    p[0] = (uint8_t)x;
    p[1] = (uint8_t)(x >> 8);
}
static inline void put32(uint8_t *p, uint32_t x) {
    p[0] = (uint8_t)x;
    p[1] = (uint8_t)(x >> 8);
    p[2] = (uint8_t)(x >> 16);
    p[3] = (uint8_t)(x >> 24);
}

static int64_t now_ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

/* -------------------- UTF-8 & 3GPP TS 31.111 Text Decoding -------------------- */
static size_t utf8_append_cp(char *out, size_t cap, size_t pos, uint32_t cp) {
    if (cp < 0x80) {
        if (pos + 1 < cap) out[pos++] = (char)cp;
    } else if (cp < 0x800) {
        if (pos + 2 < cap) {
            out[pos++] = (char)(0xC0 | (cp >> 6));
            out[pos++] = (char)(0x80 | (cp & 0x3F));
        }
    } else if (cp < 0x10000) {
        if (pos + 3 < cap) {
            out[pos++] = (char)(0xE0 | (cp >> 12));
            out[pos++] = (char)(0x80 | ((cp >> 6) & 0x3F));
            out[pos++] = (char)(0x80 | (cp & 0x3F));
        }
    }
    return pos;
}

/* Decode 3GPP TS 31.111 Annex A (UCS2 0x80/0x81/0x82) or DCS-prefixed text string */
static void decode_stk_text(const uint8_t *data, size_t len, bool has_dcs, char *out, size_t cap) {
    if (!cap) return;
    out[0] = '\0';
    if (!data || !len) return;

    size_t pos = 0;
    uint8_t dcs = 0x04; /* default 8-bit */
    const uint8_t *p = data;
    size_t n = len;

    if (has_dcs) {
        dcs = p[0];
        p++;
        n--;
    }
    if (!n) return;

    /* UCS2 (DCS == 0x08) or Annex A 0x80 prefix */
    if ((has_dcs && dcs == 0x08) || (!has_dcs && p[0] == 0x80)) {
        if (!has_dcs && p[0] == 0x80) { p++; n--; }
        for (size_t i = 0; i + 1 < n; i += 2) {
            uint16_t cp = ((uint16_t)p[i] << 8) | p[i + 1];
            if (cp == 0xFFFF) break;
            pos = utf8_append_cp(out, cap, pos, cp);
        }
        out[pos] = '\0';
        return;
    }

    /* Annex A 0x81 half-page UCS2 */
    if (!has_dcs && p[0] == 0x81 && n >= 3) {
        size_t cnt = p[1];
        uint16_t base = (uint16_t)p[2] << 7;
        p += 3; n -= 3;
        if (cnt > n) cnt = n;
        for (size_t i = 0; i < cnt; i++) {
            uint32_t cp = (p[i] & 0x80) ? (uint32_t)(base + (p[i] & 0x7F)) : (uint32_t)p[i];
            pos = utf8_append_cp(out, cap, pos, cp);
        }
        out[pos] = '\0';
        return;
    }

    /* Annex A 0x82 full-base UCS2 */
    if (!has_dcs && p[0] == 0x82 && n >= 4) {
        size_t cnt = p[1];
        uint16_t base = ((uint16_t)p[2] << 8) | p[3];
        p += 4; n -= 4;
        if (cnt > n) cnt = n;
        for (size_t i = 0; i < cnt; i++) {
            uint32_t cp = (p[i] & 0x80) ? (uint32_t)(base + (p[i] & 0x7F)) : (uint32_t)p[i];
            pos = utf8_append_cp(out, cap, pos, cp);
        }
        out[pos] = '\0';
        return;
    }

    /* GSM 7-bit packed (DCS == 0x00) */
    if (has_dcs && dcs == 0x00) {
        size_t bit_pos = 0;
        while (bit_pos + 7 <= n * 8) {
            size_t byte_i = bit_pos / 8;
            size_t bit_off = bit_pos % 8;
            uint16_t val = p[byte_i];
            if (byte_i + 1 < n) val |= (uint16_t)p[byte_i + 1] << 8;
            uint8_t septet = (uint8_t)((val >> bit_off) & 0x7F);
            if (septet == 0x0D && bit_pos + 7 == n * 8) break;
            pos = utf8_append_cp(out, cap, pos, septet >= 0x20 ? septet : ' ');
            bit_pos += 7;
        }
        out[pos] = '\0';
        return;
    }

    /* Default 8-bit ASCII/Latin-1 */
    for (size_t i = 0; i < n; i++) {
        if (p[i] == 0xFF) break;
        pos = utf8_append_cp(out, cap, pos, p[i]);
    }
    out[pos] = '\0';
}

/* -------------------- Parsed STK Proactive Command -------------------- */
typedef struct {
    bool     active;
    uint32_t uim_ref_id;
    uint8_t  slot;
    uint8_t  cmd_num;
    uint8_t  cmd_type;
    uint8_t  cmd_qual;
    uint8_t  min_len;
    uint8_t  max_len;
    bool     digits_only;
    bool     ucs2_input;
    bool     hide_input;
    bool     packed_input;
    bool     yes_no;
    bool     immediate_resp;
    char     text[512];
    int      item_count;
    uint8_t  item_ids[16];
    char     item_labels[16][96];
    int64_t  deadline_ms;
} stk_prompt_t;

static bool parse_ber_len(const uint8_t *p, size_t rem, size_t *out_len, size_t *hdr_bytes) {
    if (rem < 1) return false;
    if (p[0] < 0x80) {
        *out_len = p[0];
        *hdr_bytes = 1;
        return 1 + *out_len <= rem;
    }
    if (p[0] == 0x81 && rem >= 2) {
        *out_len = p[1];
        *hdr_bytes = 2;
        return 2 + *out_len <= rem;
    }
    if (p[0] == 0x82 && rem >= 3) {
        *out_len = ((size_t)p[1] << 8) | p[2];
        *hdr_bytes = 3;
        return 3 + *out_len <= rem;
    }
    return false;
}

static bool parse_proactive_cmd(const uint8_t *raw, size_t raw_len, uint32_t ref_id,
                                uint8_t slot, stk_prompt_t *out) {
    memset(out, 0, sizeof(*out));
    out->uim_ref_id = ref_id;
    out->slot = slot ? slot : 1;
    if (raw_len < 4 || raw[0] != 0xD0) return false;

    size_t body_len = 0, hdr_sz = 0;
    if (!parse_ber_len(raw + 1, raw_len - 1, &body_len, &hdr_sz)) return false;

    const uint8_t *p = raw + 1 + hdr_sz;
    size_t rem = body_len;

    while (rem >= 2) {
        uint8_t tag = p[0] & 0x7F;
        size_t tlen = 0, thdr = 0;
        if (!parse_ber_len(p + 1, rem - 1, &tlen, &thdr)) break;
        const uint8_t *v = p + 1 + thdr;

        if (tag == 0x01 && tlen >= 3) { /* Command Details */
            out->cmd_num = v[0];
            out->cmd_type = v[1];
            out->cmd_qual = v[2];
        } else if (tag == 0x0D && tlen >= 1) { /* Text String */
            decode_stk_text(v, tlen, true, out->text, sizeof(out->text));
        } else if (tag == 0x05 && tlen >= 1 && out->text[0] == '\0') { /* Alpha Identifier */
            decode_stk_text(v, tlen, false, out->text, sizeof(out->text));
        } else if (tag == 0x11 && tlen >= 2) { /* Response Length */
            out->min_len = v[0];
            out->max_len = v[1];
        } else if (tag == 0x0F && tlen >= 2 && out->item_count < 16) { /* Item */
            int idx = out->item_count++;
            out->item_ids[idx] = v[0];
            decode_stk_text(v + 1, tlen - 1, false, out->item_labels[idx], sizeof(out->item_labels[idx]));
        } else if (tag == 0x2B) { /* Immediate Response */
            out->immediate_resp = true;
        }

        size_t adv = 1 + thdr + tlen;
        p += adv;
        rem -= adv;
    }

    if (out->cmd_type == STK_CMD_GET_INPUT) {
        out->digits_only  = !(out->cmd_qual & 0x01);
        out->ucs2_input   = !!(out->cmd_qual & 0x02);
        out->hide_input   = !!(out->cmd_qual & 0x04);
        out->packed_input = !!(out->cmd_qual & 0x08);
    } else if (out->cmd_type == STK_CMD_GET_INKEY) {
        out->digits_only = !(out->cmd_qual & 0x01);
        out->ucs2_input  = !!(out->cmd_qual & 0x02);
        out->yes_no      = !!(out->cmd_qual & 0x04);
    }

    out->active = (out->cmd_type != 0);
    out->deadline_ms = now_ms() + 55000;
    return out->active;
}

static inline uint8_t to_swapped_bcd(int v) {
    int hi = (v / 10) % 10;
    int lo = v % 10;
    return (uint8_t)((lo << 4) | hi);
}

/* -------------------- Terminal Response Builder -------------------- */
static size_t build_tr(const stk_prompt_t *p, uint8_t result, const char *input,
                       uint8_t item_id, uint8_t *tr, size_t cap) {
    size_t pos = 0;
    if (cap < 32) return 0;

    /* Command Details (0x81) */
    tr[pos++] = 0x81; tr[pos++] = 0x03;
    tr[pos++] = p->cmd_num; tr[pos++] = p->cmd_type; tr[pos++] = p->cmd_qual;
    /* Device Identities (0x82): ME (0x82) -> UICC (0x81) */
    tr[pos++] = 0x82; tr[pos++] = 0x02; tr[pos++] = 0x82; tr[pos++] = 0x81;
    /* Result (0x83) */
    tr[pos++] = 0x83; tr[pos++] = 0x01; tr[pos++] = result;

    if (result == STK_RES_OK) {
        if (p->cmd_type == STK_CMD_PROVIDE_LOCAL_INFO) {
            if (p->cmd_qual == 0x03) {
                /* 3GPP TS 31.111 8.39 Date-Time and Time Zone (Tag 0xA6, len 7) */
                time_t now = time(NULL);
                struct tm lt;
                localtime_r(&now, &lt);
                long gmtoff = lt.tm_gmtoff;
                int quarters = (int)(gmtoff / 900);
                int neg = (quarters < 0);
                if (neg) quarters = -quarters;
                uint8_t tz_bcd = to_swapped_bcd(quarters);
                if (neg) tz_bcd |= 0x08; /* sign bit in bit 3 of low nibble */
                tr[pos++] = 0xA6; tr[pos++] = 0x07;
                tr[pos++] = to_swapped_bcd((lt.tm_year + 1900) % 100);
                tr[pos++] = to_swapped_bcd(lt.tm_mon + 1);
                tr[pos++] = to_swapped_bcd(lt.tm_mday);
                tr[pos++] = to_swapped_bcd(lt.tm_hour);
                tr[pos++] = to_swapped_bcd(lt.tm_min);
                tr[pos++] = to_swapped_bcd(lt.tm_sec);
                tr[pos++] = tz_bcd;
            } else if (p->cmd_qual == 0x04) {
                /* Language setting (Tag 0xAD, len 2): "zh" */
                tr[pos++] = 0xAD; tr[pos++] = 0x02;
                tr[pos++] = 'z'; tr[pos++] = 'h';
            }
        } else if ((p->cmd_type == STK_CMD_GET_INPUT || p->cmd_type == STK_CMD_GET_INKEY) && input) {
            size_t in_len = strlen(input);
            if (p->cmd_type == STK_CMD_GET_INKEY && p->yes_no) {
                /* Yes/No response: DCS=0x04, 0x01=Yes, 0x00=No */
                tr[pos++] = 0x8D; tr[pos++] = 0x02; tr[pos++] = 0x04;
                tr[pos++] = (input[0] == '1' || input[0] == 'y' || input[0] == 'Y') ? 0x01 : 0x00;
            } else if (p->ucs2_input) {
                size_t bytes = in_len * 2;
                if (pos + 4 + bytes <= cap && bytes + 1 < 128) {
                    tr[pos++] = 0x8D;
                    tr[pos++] = (uint8_t)(bytes + 1);
                    tr[pos++] = 0x08; /* UCS2 */
                    for (size_t i = 0; i < in_len; i++) {
                        tr[pos++] = 0x00;
                        tr[pos++] = (uint8_t)input[i];
                    }
                }
            } else if (p->packed_input) {
                /* 3GPP TS 31.111 / TS 23.038 GSM 7-bit packed format (DCS=0x00) */
                size_t packed_len = (in_len * 7 + 7) / 8;
                if (pos + 4 + packed_len <= cap && packed_len + 1 < 128) {
                    tr[pos++] = 0x8D;
                    tr[pos++] = (uint8_t)(packed_len + 1);
                    tr[pos++] = 0x00; /* GSM 7-bit packed */
                    uint8_t *dst = tr + pos;
                    memset(dst, 0, packed_len);
                    for (size_t i = 0; i < in_len; i++) {
                        uint8_t septet = (uint8_t)input[i] & 0x7F;
                        size_t bit_pos = i * 7;
                        size_t bi = bit_pos / 8;
                        size_t bo = bit_pos % 8;
                        dst[bi] |= (uint8_t)(septet << bo);
                        if (bo > 1 && bi + 1 < packed_len)
                            dst[bi + 1] |= (uint8_t)(septet >> (8 - bo));
                    }
                    pos += packed_len;
                }
            } else {
                if (pos + 4 + in_len <= cap && in_len + 1 < 128) {
                    tr[pos++] = 0x8D;
                    tr[pos++] = (uint8_t)(in_len + 1);
                    tr[pos++] = 0x04; /* 8-bit unpacked ASCII/GSM */
                    memcpy(tr + pos, input, in_len);
                    pos += in_len;
                }
            }
        } else if (p->cmd_type == STK_CMD_SELECT_ITEM && item_id) {
            tr[pos++] = 0x90; tr[pos++] = 0x01; tr[pos++] = item_id;
        }
    }
    return pos;
}

/* -------------------- QMI CAT QRTR Client -------------------- */
typedef struct {
    int                  fd;
    struct sockaddr_qrtr addr;
    uint16_t             txn;
} qmi_cat_t;

static int qmi_discover_cat(qmi_cat_t *m) {
    struct sockaddr_qrtr ctrl = {0}, from;
    struct qrtr_ctrl_pkt lookup = { .cmd = htole32(QRTR_TYPE_NEW_LOOKUP) };
    socklen_t len = sizeof(ctrl);
    m->fd = socket(AF_QIPCRTR, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (m->fd < 0 || getsockname(m->fd, (struct sockaddr *)&ctrl, &len) < 0) return -1;
    ctrl.sq_port = QRTR_PORT_CTRL;
    lookup.server.service = htole32(SERVICE_CAT);
    if (sendto(m->fd, &lookup, sizeof(lookup), 0, (struct sockaddr *)&ctrl, len) < 0) return -1;
    int64_t deadline = now_ms() + 3000;
    for (;;) {
        int64_t left = deadline - now_ms();
        struct pollfd p = { .fd = m->fd, .events = POLLIN };
        if (left <= 0 || poll(&p, 1, (int)left) <= 0) return -1;
        struct qrtr_ctrl_pkt msg;
        socklen_t flen = sizeof(from);
        ssize_t n = recvfrom(m->fd, &msg, sizeof(msg), 0, (struct sockaddr *)&from, &flen);
        if (n != sizeof(msg) || from.sq_port != QRTR_PORT_CTRL ||
            le32toh(msg.cmd) != QRTR_TYPE_NEW_SERVER ||
            le32toh(msg.server.service) != SERVICE_CAT ||
            le32toh(msg.server.node) != MODEM_NODE || !msg.server.port)
            continue;
        m->addr = (struct sockaddr_qrtr){
            .sq_family = AF_QIPCRTR,
            .sq_node   = MODEM_NODE,
            .sq_port   = le32toh(msg.server.port)
        };
        return 0;
    }
}

typedef struct {
    size_t  len;
    uint8_t data[4096];
} queued_ind_t;

static queued_ind_t g_ind_q[8];
static int g_ind_q_head = 0, g_ind_q_tail = 0;

static void enqueue_ind(const uint8_t *buf, size_t len) {
    int next = (g_ind_q_tail + 1) % 8;
    if (next == g_ind_q_head || len > sizeof(g_ind_q[0].data)) return;
    memcpy(g_ind_q[g_ind_q_tail].data, buf, len);
    g_ind_q[g_ind_q_tail].len = len;
    g_ind_q_tail = next;
}

static bool dequeue_ind(uint8_t *buf, size_t *len_out) {
    if (g_ind_q_head == g_ind_q_tail) return false;
    size_t len = g_ind_q[g_ind_q_head].len;
    memcpy(buf, g_ind_q[g_ind_q_head].data, len);
    *len_out = len;
    g_ind_q_head = (g_ind_q_head + 1) % 8;
    return true;
}

static int qmi_send_req(qmi_cat_t *m, uint16_t msg_id, const uint8_t *payload, size_t len,
                        uint8_t *rx_out, size_t rx_cap, size_t *rx_len_out) {
    uint8_t tx[1024] = {0}, rx[4096];
    if (len + 7 > sizeof(tx)) return -1;
    uint16_t txn = ++m->txn;
    tx[0] = 0x00; /* Request */
    put16(tx + 1, txn);
    put16(tx + 3, msg_id);
    put16(tx + 5, (uint16_t)len);
    if (len) memcpy(tx + 7, payload, len);
    if (sendto(m->fd, tx, len + 7, 0, (struct sockaddr *)&m->addr, sizeof(m->addr)) < 0) return -1;

    int64_t deadline = now_ms() + 4000;
    for (;;) {
        int64_t left = deadline - now_ms();
        struct pollfd p = { .fd = m->fd, .events = POLLIN };
        if (left <= 0 || poll(&p, 1, (int)left) <= 0) return -1;
        struct sockaddr_qrtr from;
        socklen_t flen = sizeof(from);
        ssize_t n = recvfrom(m->fd, rx, sizeof(rx), 0, (struct sockaddr *)&from, &flen);
        if (n < 7 || from.sq_node != m->addr.sq_node || from.sq_port != m->addr.sq_port) continue;
        if (rx[0] == 0x04) {
            /* Preserve asynchronous QMI_CAT indications arriving before the 0x02 response! */
            enqueue_ind(rx, (size_t)n);
            continue;
        }
        if (rx[0] != 0x02 || le16(rx + 1) != txn || le16(rx + 3) != msg_id) continue;
        size_t plen = (size_t)n - 7;
        if (rx_out && rx_len_out) {
            size_t cp = plen < rx_cap ? plen : rx_cap;
            memcpy(rx_out, rx + 7, cp);
            *rx_len_out = cp;
        }
        /* Check TLV 0x02 QMI result */
        const uint8_t *q = rx + 7;
        size_t rem = plen;
        while (rem >= 3) {
            uint8_t t = q[0];
            uint16_t l = le16(q + 1);
            if (3u + l > rem) break;
            if (t == 0x02 && l == 4) {
                uint16_t res = le16(q + 3);
                uint16_t err = le16(q + 5);
                if (res != 0) {
                    stk_log("[u60-stk-cat] QMI 0x%04x error=0x%04x\n", msg_id, err);
                    return (int)err;
                }
                return 0;
            }
            q += 3 + l;
            rem -= 3 + l;
        }
        return 0;
    }
}

static int qmi_cat_register_events(qmi_cat_t *m, uint32_t mask, uint8_t slot_mask) {
    uint8_t req[32];
    size_t pos = 0;
    /* TLV 0x10: Raw Event Report Mask (uint32) */
    req[pos++] = 0x10; put16(req + pos, 4); pos += 2;
    put32(req + pos, mask); pos += 4;
    if (slot_mask) {
        /* TLV 0x12: Slot Mask (uint8: bit0=Slot1, bit1=Slot2) */
        req[pos++] = 0x12; put16(req + pos, 1); pos += 2;
        req[pos++] = slot_mask;
    }
    uint8_t resp[256];
    size_t rlen = 0;
    int rc = qmi_send_req(m, QMI_CAT_SET_EVENT_REPORT, req, pos, resp, sizeof(resp), &rlen);
    if (rc == 0 && g_verbose) {
        uint32_t err_mask = 0;
        const uint8_t *q = resp;
        size_t rem = rlen;
        while (rem >= 3) {
            uint8_t t = q[0]; uint16_t l = le16(q + 1);
            if (3u + l > rem) break;
            if (t == 0x10 && l == 4) err_mask = le32(q + 3);
            q += 3 + l; rem -= 3 + l;
        }
        stk_log("[u60-stk-cat] SET_EVENT_REPORT OK (requested=0x%08x, err_mask=0x%08x, slot_mask=0x%02x)\n",
                mask, err_mask, slot_mask);
    }
    return rc;
}

static int qmi_cat_send_tr(qmi_cat_t *m, const stk_prompt_t *p, uint8_t result,
                           const char *input, uint8_t item_id) {
    uint8_t tr[256];
    size_t tr_len = build_tr(p, result, input, item_id, tr, sizeof(tr));
    if (!tr_len) return -1;

    uint8_t req[300];
    size_t pos = 0;
    /* TLV 0x01: Terminal Response { u32 uim_ref_id, u16 tr_len, u8 tr[tr_len] } */
    req[pos++] = 0x01;
    put16(req + pos, (uint16_t)(6 + tr_len)); pos += 2;
    put32(req + pos, p->uim_ref_id); pos += 4;
    put16(req + pos, (uint16_t)tr_len); pos += 2;
    memcpy(req + pos, tr, tr_len); pos += tr_len;
    /* TLV 0x10: Slot */
    req[pos++] = 0x10; put16(req + pos, 1); pos += 2;
    req[pos++] = p->slot ? p->slot : 1;

    int rc = qmi_send_req(m, QMI_CAT_SEND_TR, req, pos, NULL, 0, NULL);
    /* Wipe TR buffer (may contain user PIN) */
    memset(tr, 0, sizeof(tr));
    memset(req, 0, sizeof(req));
    if (g_verbose) {
        stk_log("[u60-stk-cat] SEND_TR ref=0x%x cmd=0x%02x res=0x%02x -> rc=%d\n",
                p->uim_ref_id, p->cmd_type, result, rc);
    }
    return rc;
}

/* -------------------- Unix Socket IPC for u60-screen-ui -------------------- */
static int setup_unix_server(void) {
    unlink(STK_SOCK_PATH);
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) return -1;
    struct sockaddr_un sa = {0};
    sa.sun_family = AF_UNIX;
    strncpy(sa.sun_path, STK_SOCK_PATH, sizeof(sa.sun_path) - 1);
    if (bind(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0 || listen(fd, 4) < 0) {
        close(fd);
        return -1;
    }
    chmod(STK_SOCK_PATH, 0600);
    return fd;
}

static void json_escape_append(char *dst, size_t cap, size_t *pos, const char *s) {
    for (; s && *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') {
            if (*pos + 2 < cap) { dst[(*pos)++] = '\\'; dst[(*pos)++] = (char)c; }
        } else if (c == '\n') {
            if (*pos + 2 < cap) { dst[(*pos)++] = '\\'; dst[(*pos)++] = 'n'; }
        } else if (c == '\r') {
            continue;
        } else if (c >= 0x20) {
            if (*pos + 1 < cap) dst[(*pos)++] = (char)c;
        }
    }
    if (*pos < cap) dst[*pos] = '\0';
}

static void format_prompt_json(const stk_prompt_t *p, char *buf, size_t cap) {
    size_t pos = 0;
    pos += (size_t)snprintf(buf + pos, cap - pos,
        "{\"active\":%s,\"ref\":%u,\"slot\":%u,\"cmd\":%u,\"min\":%u,\"max\":%u,"
        "\"digits\":%s,\"hide\":%s,\"yesno\":%s,\"text\":\"",
        p->active ? "true" : "false", p->uim_ref_id, p->slot, p->cmd_type,
        p->min_len, p->max_len,
        p->digits_only ? "true" : "false",
        p->hide_input ? "true" : "false",
        p->yes_no ? "true" : "false");
    json_escape_append(buf, cap, &pos, p->text);
    pos += (size_t)snprintf(buf + pos, cap - pos, "\",\"items\":[");
    for (int i = 0; i < p->item_count && pos + 16 < cap; i++) {
        if (i) buf[pos++] = ',';
        pos += (size_t)snprintf(buf + pos, cap - pos, "{\"id\":%u,\"label\":\"", p->item_ids[i]);
        json_escape_append(buf, cap, &pos, p->item_labels[i]);
        pos += (size_t)snprintf(buf + pos, cap - pos, "\"}");
    }
    snprintf(buf + pos, cap - pos, "]}\n");
}

static void save_setup_menu_json(const stk_prompt_t *m) {
    if (!m || m->item_count <= 0) return;
    char jbuf[2048];
    size_t pos = 0;
    pos += (size_t)snprintf(jbuf + pos, sizeof(jbuf) - pos, "{\"title\":\"");
    json_escape_append(jbuf, sizeof(jbuf), &pos, m->text);
    pos += (size_t)snprintf(jbuf + pos, sizeof(jbuf) - pos, "\",\"items\":[");
    for (int i = 0; i < m->item_count && pos + 20 < sizeof(jbuf); i++) {
        if (i) jbuf[pos++] = ',';
        pos += (size_t)snprintf(jbuf + pos, sizeof(jbuf) - pos, "{\"id\":%u,\"label\":\"", m->item_ids[i]);
        json_escape_append(jbuf, sizeof(jbuf), &pos, m->item_labels[i]);
        pos += (size_t)snprintf(jbuf + pos, sizeof(jbuf) - pos, "\"}");
    }
    snprintf(jbuf + pos, sizeof(jbuf) - pos, "]}\n");
    FILE *fp = fopen(STK_MENU_JSON ".tmp", "w");
    if (fp) {
        fputs(jbuf, fp);
        fclose(fp);
        rename(STK_MENU_JSON ".tmp", STK_MENU_JSON);
    }
}

static int qmi_cat_select_menu(qmi_cat_t *m, uint8_t slot, uint8_t item_id) {
    /* 3GPP TS 31.111 Menu Selection Envelope (0xD3):
     * D3 07 82 02 01 81 90 01 <item_id> */
    uint8_t env[9] = { 0xD3, 0x07, 0x82, 0x02, 0x01, 0x81, 0x90, 0x01, item_id };
    uint8_t req[32];
    size_t pos = 0;
    /* TLV 0x01: Envelope Command { u16 cmd_type(1=MenuSelection), u16 len, u8 data[len] } */
    req[pos++] = 0x01; put16(req + pos, (uint16_t)(4 + sizeof(env))); pos += 2;
    put16(req + pos, 1); pos += 2;
    put16(req + pos, (uint16_t)sizeof(env)); pos += 2;
    memcpy(req + pos, env, sizeof(env)); pos += sizeof(env);
    /* TLV 0x10: Slot */
    req[pos++] = 0x10; put16(req + pos, 1); pos += 2;
    req[pos++] = slot ? slot : 1;
    int rc = qmi_send_req(m, QMI_CAT_SEND_ENVELOPE_CMD, req, pos, NULL, 0, NULL);
    stk_log("[u60-stk-cat] SEND_ENVELOPE(MenuSelection item=%u slot=%u) -> rc=%d\n", item_id, slot, rc);
    return rc;
}

static void qmi_cat_dump_diag(qmi_cat_t *m) {
    uint8_t resp[512];
    size_t rlen = 0;

    /* QMI_CAT_GET_CACHED_PROACTIVE_CMD (0x0024): TLV 0x01 = u32 cmd_id (1=SetupMenu), TLV 0x10 = u8 slot (1) */
    uint8_t creq[11] = { 0x01, 0x04, 0x00, 0x01, 0x00, 0x00, 0x00,  0x10, 0x01, 0x00, 0x01 };
    if (qmi_send_req(m, QMI_CAT_GET_CACHED_CMD, creq, sizeof(creq), resp, sizeof(resp), &rlen) == 0) {
        const uint8_t *q = resp;
        size_t rem = rlen;
        while (rem >= 3) {
            uint8_t t = q[0]; uint16_t l = le16(q + 1);
            if (3u + l > rem) break;
            if (t == 0x01 && l > 6) {
                uint32_t ref_id = le32(q + 3);
                uint16_t raw_len = le16(q + 7);
                if (6u + raw_len <= l) {
                    stk_prompt_t menu;
                    if (parse_proactive_cmd(q + 9, raw_len, ref_id, 1, &menu)) {
                        save_setup_menu_json(&menu);
                        if (g_verbose) {
                            stk_log("[u60-stk-cat] CACHED_SETUP_MENU: \"%s\" (%d items)\n", menu.text, menu.item_count);
                            for (int k = 0; k < menu.item_count; k++)
                                stk_log("    item[%u (0x%02x)]: %s\n", menu.item_ids[k], menu.item_ids[k], menu.item_labels[k]);
                        }
                    }
                }
            }
            q += 3 + l; rem -= 3 + l;
        }
    }
}

static int qmi_cat_connect_and_register(qmi_cat_t *cat, uint32_t *active_mask_out, int max_tries) {
    int rc = -1;
    for (int t = 0; t < max_tries && !g_stop; t++) {
        if (t > 0) sleep(1);
        if (cat->fd >= 0) {
            close(cat->fd);
            cat->fd = -1;
        }
        cat->txn = 0;
        if (qmi_discover_cat(cat) < 0) {
            stk_log("[u60-stk-cat] discover QMI_CAT attempt %d/%d failed\n", t + 1, max_tries);
            continue;
        }
        if (g_verbose) {
            stk_log("[u60-stk-cat] Connected to QMI_CAT node=%u port=%u\n", cat->addr.sq_node, cat->addr.sq_port);
            qmi_cat_dump_diag(cat);
        }
        /* Claim full Dec-25 proven mask (0x001e0c3f): UI/menu/session-end/tone + SEND_SMS (1<<5)
         * + bits 17..20. Without 0x001e0020, Qualcomm GSTK withholds TLV 0x4E (cmd=0x26
         * PROVIDE_LOCAL_INFO Date/Time), stalling each OTA round-trip for ~2 minutes. */
        uint32_t mask = g_mask_override ? g_mask_override :
                        (CAT_EVT_DISPLAY_TEXT | CAT_EVT_GET_INKEY | CAT_EVT_GET_INPUT |
                         CAT_EVT_SETUP_MENU | CAT_EVT_SELECT_ITEM | CAT_EVT_SEND_SMS |
                         CAT_EVT_END_PROACTIVE | CAT_EVT_PLAY_TONE |
                         CAT_EVT_PROVIDE_LOCAL_LANG | CAT_EVT_BIP_EVENTS |
                         CAT_EVT_BROWSER_TERM | CAT_EVT_PROVIDE_LOCAL_TIME);
        if (qmi_cat_register_events(cat, mask, 0x03) == 0) {
            if (active_mask_out) *active_mask_out = mask;
            return 0;
        }
        mask = CAT_EVT_DISPLAY_TEXT | CAT_EVT_GET_INKEY | CAT_EVT_GET_INPUT |
               CAT_EVT_SETUP_MENU | CAT_EVT_SELECT_ITEM | CAT_EVT_SEND_SMS |
               CAT_EVT_END_PROACTIVE;
        if (qmi_cat_register_events(cat, mask, 0x03) == 0 ||
            qmi_cat_register_events(cat, mask, 0) == 0) {
            if (active_mask_out) *active_mask_out = mask;
            return 0;
        }
        rc = -1;
    }
    return rc;
}

static int qmi_cat_reconnect(qmi_cat_t *cat, uint32_t *active_mask_out) {
    stk_log("[u60-stk-cat] Reconnecting to QMI_CAT...\n");
    return qmi_cat_connect_and_register(cat, active_mask_out, 5);
}

int main(int argc, char **argv) {
    if (!getenv("TZ") || !*getenv("TZ")) {
        char tzbuf[64] = "CST-8";
        FILE *ftz = fopen("/etc/TZ", "r");
        if (ftz) {
            if (fgets(tzbuf, sizeof(tzbuf), ftz)) {
                size_t l = strlen(tzbuf);
                while (l > 0 && (tzbuf[l - 1] == '\n' || tzbuf[l - 1] == '\r' || tzbuf[l - 1] == ' '))
                    tzbuf[--l] = '\0';
            }
            fclose(ftz);
        }
        if (tzbuf[0]) { setenv("TZ", tzbuf, 1); tzset(); }
    }
    int auto_menu_id = 0;
    int test_mode = 0;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-v") || !strcmp(argv[i], "--verbose")) g_verbose = true;
        else if (!strcmp(argv[i], "-i") || !strcmp(argv[i], "--interactive")) { g_interactive = true; g_verbose = true; }
        else if (!strcmp(argv[i], "--menu") && i + 1 < argc) { auto_menu_id = atoi(argv[++i]); g_verbose = true; }
        else if (!strcmp(argv[i], "--mask") && i + 1 < argc) { g_mask_override = (uint32_t)strtoul(argv[++i], NULL, 0); g_verbose = true; }
        else if (!strcmp(argv[i], "--test-pin")) { test_mode = 4; g_verbose = true; }
        else if (!strcmp(argv[i], "--test-mode") && i + 1 < argc) { test_mode = atoi(argv[++i]); g_verbose = true; }
    }

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    signal(SIGPIPE, SIG_IGN);

    qmi_cat_t cat = { .fd = -1 };
    uint32_t active_mask = 0;
    if (qmi_cat_connect_and_register(&cat, &active_mask, 5) != 0) {
        stk_log("[u60-stk-cat] ERROR: failed to connect/register QMI_CAT (svc 10) on QRTR node 3\n");
        if (cat.fd >= 0) close(cat.fd);
        return 1;
    }

    if (auto_menu_id > 0) {
        qmi_cat_select_menu(&cat, 1, (uint8_t)auto_menu_id);
        auto_menu_id = 0;
    }

    int srv_fd = setup_unix_server();
    /* Wake sleeping u60-screen-ui so it connects to our fresh socket immediately */
    (void)system("kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true");
    int cli_fd = -1;
    uint8_t menu_slot = 1;
    stk_prompt_t cur = {0};

    if (test_mode >= 1 && test_mode <= 4) {
        cur.active = true;
        cur.uim_ref_id = 0xdeadbeef;
        cur.slot = 1;
        cur.deadline_ms = now_ms() + 55000;
        if (test_mode == 1) {
            /* Mode 1: 消息认证 (DISPLAY_TEXT with verification code) */
            cur.cmd_type = STK_CMD_DISPLAY_TEXT;
            cur.cmd_qual = 0x81;
            snprintf(cur.text, sizeof(cur.text), "【验证码】尊敬的用户，您的移动办公登录验证码为706238。");
        } else if (test_mode == 2) {
            /* Mode 2: 一键认证 (DISPLAY_TEXT one-tap confirm) */
            cur.cmd_type = STK_CMD_DISPLAY_TEXT;
            cur.cmd_qual = 0x81;
            snprintf(cur.text, sizeof(cur.text), "您好！您正在通过“SIM快捷”功能登录中移网大学习平台，请确认是否继续登录操作。");
        } else if (test_mode == 3) {
            /* Mode 3: 动态口令认证 (GET_INPUT with embedded dynamic code) */
            cur.cmd_type = STK_CMD_GET_INPUT;
            cur.min_len = 6;
            cur.max_len = 8;
            cur.digits_only = true;
            cur.hide_input = false;
            snprintf(cur.text, sizeof(cur.text), "【验证码：443984】尊敬的用户，您正在使用验证码登录系统，请在输入框中填写验证码，点击“确定”进行登录。");
        } else {
            /* Mode 4: 固定口令认证 (GET_INPUT masked 6-8 digit preset password) */
            cur.cmd_type = STK_CMD_GET_INPUT;
            cur.min_len = 6;
            cur.max_len = 8;
            cur.digits_only = true;
            cur.hide_input = true;
            snprintf(cur.text, sizeof(cur.text), "您好！您正在通过手机登录的方式进行登录139邮箱，请确认是否继续进行登录操作。");
        }
        (void)system("kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true");
    }

    while (!g_stop) {
        if (cur.active && now_ms() >= cur.deadline_ms) {
            if (g_verbose) stk_log("[u60-stk-cat] Prompt ref=0x%x timed out -> sending NO_RESPONSE\n", cur.uim_ref_id);
            qmi_cat_send_tr(&cat, &cur, STK_RES_NO_RESPONSE, NULL, 0);
            memset(&cur, 0, sizeof(cur));
            if (cli_fd >= 0) {
                const char *clr = "{\"active\":false}\n";
                (void)write(cli_fd, clr, strlen(clr));
            }
        }

        struct pollfd pfds[3];
        int nfds = 0;
        pfds[nfds++] = (struct pollfd){ .fd = cat.fd, .events = POLLIN };
        int srv_idx = -1, cli_idx = -1;
        if (srv_fd >= 0) { srv_idx = nfds; pfds[nfds++] = (struct pollfd){ .fd = srv_fd, .events = POLLIN }; }
        if (cli_fd >= 0) { cli_idx = nfds; pfds[nfds++] = (struct pollfd){ .fd = cli_fd, .events = POLLIN }; }

        bool have_queued = (g_ind_q_head != g_ind_q_tail);
        int rc = have_queued ? 1 : poll(pfds, (nfds_t)nfds, 250);
        if (rc <= 0) continue;

        /* 1. Incoming QMI_CAT Indication (queued or fresh) */
        if (have_queued || (pfds[0].revents & (POLLIN | POLLERR | POLLHUP))) {
            uint8_t rx[4096];
            ssize_t n = 0;
            if (have_queued) {
                size_t qlen = 0;
                if (dequeue_ind(rx, &qlen)) n = (ssize_t)qlen;
            } else {
                struct sockaddr_qrtr from;
                socklen_t flen = sizeof(from);
                n = recvfrom(cat.fd, rx, sizeof(rx), 0, (struct sockaddr *)&from, &flen);
                if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
                    stk_log("[u60-stk-cat] QRTR recvfrom error (%d: %s), reconnecting\n", errno, strerror(errno));
                    memset(&cur, 0, sizeof(cur));
                    qmi_cat_reconnect(&cat, &active_mask);
                    continue;
                }
            }
            if (g_verbose && n >= 7) {
                stk_log("[u60-stk-cat] RX QMI ctrl=0x%02x txn=0x%04x msg=0x%04x len=%zd\n",
                        rx[0], le16(rx + 1), le16(rx + 3), n);
            }
            if (n >= 7 && rx[0] == 0x04 && le16(rx + 3) == QMI_CAT_EVENT_REPORT_IND) {
                const uint8_t *q = rx + 7;
                size_t rem = (size_t)n - 7;
                uint8_t slot = 1;
                const uint8_t *cmd_tlv = NULL;
                uint16_t cmd_tlv_len = 0;
                uint8_t cmd_tlv_type = 0;
                bool is_end = false;

                while (rem >= 3) {
                    uint8_t t = q[0];
                    uint16_t l = le16(q + 1);
                    if (3u + l > rem) break;
                    if (g_verbose) {
                        char hexbuf[256];
                        size_t hp = 0;
                        for (uint16_t k = 0; k < l && k < 64 && hp + 3 < sizeof(hexbuf); k++)
                            hp += (size_t)snprintf(hexbuf + hp, sizeof(hexbuf) - hp, "%02x", q[3 + k]);
                        hexbuf[hp] = '\0';
                        stk_log("  TLV[0x%02x len=%u] %s\n", t, l, hexbuf);
                    }
                    if (t == 0x50 && l >= 1) slot = q[3];
                    else if (t == 0x22 && l == 1) slot = q[3];
                    else if (t == 0x1D) is_end = true;
                    else if (((t >= 0x10 && t <= 0x16) || (t >= 0x1E && t <= 0x24) || t == 0x4E) && l > 6) {
                        cmd_tlv_type = t;
                        cmd_tlv = q + 3;
                        cmd_tlv_len = l;
                    }
                    q += 3 + l;
                    rem -= 3 + l;
                }

                if (is_end) {
                    if (g_verbose) stk_log("[u60-stk-cat] End Proactive Session (slot=%u)\n", slot);
                    memset(&cur, 0, sizeof(cur));
                    if (cli_fd >= 0) {
                        const char *clr = "{\"active\":false}\n";
                        (void)write(cli_fd, clr, strlen(clr));
                    }
                } else if (cmd_tlv && cmd_tlv_len > 6) {
                    uint32_t ref_id = le32(cmd_tlv);
                    uint16_t raw_len = le16(cmd_tlv + 4);
                    if (6u + raw_len <= cmd_tlv_len) {
                        stk_prompt_t next;
                        if (parse_proactive_cmd(cmd_tlv + 6, raw_len, ref_id, slot, &next)) {
                            if (g_verbose) {
                                stk_log("[u60-stk-cat] IND tlv=0x%02x slot=%u ref=0x%x cmd=0x%02x qual=0x%02x min=%u max=%u hide=%d text=\"%s\"\n",
                                        cmd_tlv_type, next.slot, next.uim_ref_id, next.cmd_type, next.cmd_qual,
                                        next.min_len, next.max_len, next.hide_input, next.text);
                                for (int k = 0; k < next.item_count; k++)
                                    stk_log("    item[%u]: %s\n", next.item_ids[k], next.item_labels[k]);
                            }
                            if (next.cmd_type == STK_CMD_PROVIDE_LOCAL_INFO) {
                                /* Reply to Date-Time (0x03) / Language (0x04) with OK; reject other qualifiers promptly
                                 * so the SIM applet never stalls waiting for a Terminal Response. */
                                uint8_t lres = (next.cmd_qual == 0x03 || next.cmd_qual == 0x04) ? STK_RES_OK : STK_RES_BEYOND_CAP;
                                qmi_cat_send_tr(&cat, &next, lres, NULL, 0);
                                continue;
                            }
                            if (next.cmd_type == STK_CMD_PLAY_TONE) {
                                /* Acknowledge tone immediately without overwriting UI modal state. */
                                qmi_cat_send_tr(&cat, &next, STK_RES_OK, NULL, 0);
                                continue;
                            }
                            if (next.cmd_type == STK_CMD_SETUP_MENU) {
                                save_setup_menu_json(&next);
                                menu_slot = next.slot;
                                /* Acknowledge SETUP_MENU immediately so Qualcomm GSTK / the SIM
                                 * applet never times out waiting for Terminal Response and loops. */
                                (void)qmi_cat_send_tr(&cat, &next, STK_RES_OK, NULL, 0);
                                if (auto_menu_id > 0) {
                                    int id = auto_menu_id;
                                    auto_menu_id = 0;
                                    qmi_cat_select_menu(&cat, next.slot, (uint8_t)id);
                                }
                                continue;
                            }
                            if (next.cmd_type != STK_CMD_DISPLAY_TEXT &&
                                next.cmd_type != STK_CMD_GET_INKEY &&
                                next.cmd_type != STK_CMD_GET_INPUT &&
                                next.cmd_type != STK_CMD_SELECT_ITEM) {
                                stk_log("[u60-stk-cat] Unsupported non-UI cmd=0x%02x qual=0x%02x -> BEYOND_CAP\n",
                                        next.cmd_type, next.cmd_qual);
                                qmi_cat_send_tr(&cat, &next, STK_RES_BEYOND_CAP, NULL, 0);
                                continue;
                            }
                            if (next.cmd_type == STK_CMD_DISPLAY_TEXT && next.immediate_resp) {
                                /* 3GPP TS 31.111 Immediate Response: reply TR OK immediately, keep text on screen */
                                qmi_cat_send_tr(&cat, &next, STK_RES_OK, NULL, 0);
                                next.uim_ref_id = 0xdeadbeef;
                            }
                            cur = next;
                            if (cli_fd >= 0) {
                                char jbuf[2048];
                                format_prompt_json(&cur, jbuf, sizeof(jbuf));
                                (void)write(cli_fd, jbuf, strlen(jbuf));
                            }
                            /* Wake u60-screen-ui immediately (even from s2idle) */
                            (void)system("kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true");
                            /* Interactive CLI test mode for live SIM verification */
                            if (g_interactive) {
                                fprintf(stderr, "\n>>> [SIM 快捷确认] %s\n", cur.text);
                                if (cur.cmd_type == STK_CMD_DISPLAY_TEXT) {
                                    fprintf(stderr, ">>> 按 Enter 确认, 输入 q 取消: ");
                                    char line[64] = {0};
                                    if (fgets(line, sizeof(line), stdin)) {
                                        uint8_t r = (line[0] == 'q' || line[0] == 'Q') ? STK_RES_USER_TERMINATED : STK_RES_OK;
                                        qmi_cat_send_tr(&cat, &cur, r, NULL, 0);
                                        memset(&cur, 0, sizeof(cur));
                                    }
                                } else if (cur.cmd_type == STK_CMD_GET_INPUT || cur.cmd_type == STK_CMD_GET_INKEY) {
                                    fprintf(stderr, ">>> 输入回复/密码 (直接回车取消): ");
                                    char line[64] = {0};
                                    if (fgets(line, sizeof(line), stdin)) {
                                        size_t ll = strlen(line);
                                        while (ll > 0 && (line[ll - 1] == '\n' || line[ll - 1] == '\r')) line[--ll] = '\0';
                                        if (ll == 0) qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
                                        else qmi_cat_send_tr(&cat, &cur, STK_RES_OK, line, 0);
                                        memset(line, 0, sizeof(line));
                                        memset(&cur, 0, sizeof(cur));
                                    }
                                } else if (cur.cmd_type == STK_CMD_SELECT_ITEM) {
                                    for (int i = 0; i < cur.item_count; i++)
                                        fprintf(stderr, "    [%u] %s\n", cur.item_ids[i], cur.item_labels[i]);
                                    fprintf(stderr, ">>> 输入选项编号 (直接回车取消): ");
                                    char line[32] = {0};
                                    if (fgets(line, sizeof(line), stdin)) {
                                        int id = atoi(line);
                                        if (id <= 0) qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
                                        else qmi_cat_send_tr(&cat, &cur, STK_RES_OK, NULL, (uint8_t)id);
                                        memset(&cur, 0, sizeof(cur));
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        /* 2. Accept UI client */
        if (srv_idx >= 0 && (pfds[srv_idx].revents & POLLIN)) {
            int nfd = accept4(srv_fd, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
            if (nfd >= 0) {
                if (cli_fd >= 0) close(cli_fd);
                cli_fd = nfd;
                if (g_verbose) stk_log("[u60-stk-cat] UI client connected (fd=%d)\n", cli_fd);
                if (cur.active) {
                    char jbuf[2048];
                    format_prompt_json(&cur, jbuf, sizeof(jbuf));
                    (void)write(cli_fd, jbuf, strlen(jbuf));
                }
            }
        }

        /* 3. Receive reply/command from u60-screen-ui:
         *    "MENU_SEL <id>\n" | "OK <input>\n" | "ITEM <id>\n" | "CANCEL\n" */
        if (cli_idx >= 0 && (pfds[cli_idx].revents & (POLLIN | POLLHUP | POLLERR))) {
            char line[256] = {0};
            ssize_t rn = read(cli_fd, line, sizeof(line) - 1);
            if (rn <= 0) {
                if (g_verbose) stk_log("[u60-stk-cat] UI client disconnected\n");
                close(cli_fd);
                cli_fd = -1;
            } else {
                size_t ll = (size_t)rn;
                while (ll > 0 && (line[ll - 1] == '\n' || line[ll - 1] == '\r')) line[--ll] = '\0';
                if (!strncmp(line, "MENU_SEL ", 9)) {
                    int mid = atoi(line + 9);
                    if (mid > 0 && mid <= 255) {
                        if (cur.active && cur.uim_ref_id != 0xdeadbeef) {
                            int trc = qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
                            if (trc == -1 && qmi_cat_reconnect(&cat, &active_mask) == 0)
                                (void)qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
                            memset(&cur, 0, sizeof(cur));
                        }
                        int mrc = qmi_cat_select_menu(&cat, menu_slot, (uint8_t)mid);
                        if (mrc == -1 && qmi_cat_reconnect(&cat, &active_mask) == 0)
                            (void)qmi_cat_select_menu(&cat, menu_slot, (uint8_t)mid);
                    }
                } else if (cur.active) {
                    if (!strncmp(line, "OK", 2)) {
                        const char *arg = (line[2] == ' ') ? (line + 3) : "";
                        if (cur.uim_ref_id != 0xdeadbeef) {
                            int trc = qmi_cat_send_tr(&cat, &cur, STK_RES_OK, arg, 0);
                            if (trc == -1 && qmi_cat_reconnect(&cat, &active_mask) == 0)
                                (void)qmi_cat_send_tr(&cat, &cur, STK_RES_OK, arg, 0);
                        } else if (g_verbose)
                            stk_log("[u60-stk-cat] TEST-PIN received OK (len=%zu)\n", strlen(arg));
                        memset(&cur, 0, sizeof(cur));
                    } else if (!strncmp(line, "ITEM ", 5)) {
                        if (cur.uim_ref_id != 0xdeadbeef) {
                            int trc = qmi_cat_send_tr(&cat, &cur, STK_RES_OK, NULL, (uint8_t)atoi(line + 5));
                            if (trc == -1 && qmi_cat_reconnect(&cat, &active_mask) == 0)
                                (void)qmi_cat_send_tr(&cat, &cur, STK_RES_OK, NULL, (uint8_t)atoi(line + 5));
                        }
                        memset(&cur, 0, sizeof(cur));
                    } else if (!strncmp(line, "CANCEL", 6)) {
                        if (cur.uim_ref_id != 0xdeadbeef) {
                            int trc = qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
                            if (trc == -1 && qmi_cat_reconnect(&cat, &active_mask) == 0)
                                (void)qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
                        } else if (g_verbose)
                            stk_log("[u60-stk-cat] TEST-PIN received CANCEL\n");
                        memset(&cur, 0, sizeof(cur));
                    }
                }
                memset(line, 0, sizeof(line));
            }
        }
    }

    if (cur.active && cur.uim_ref_id != 0xdeadbeef)
        qmi_cat_send_tr(&cat, &cur, STK_RES_USER_TERMINATED, NULL, 0);
    qmi_cat_register_events(&cat, 0, 0);
    if (cli_fd >= 0) close(cli_fd);
    if (srv_fd >= 0) close(srv_fd);
    unlink(STK_SOCK_PATH);
    close(cat.fd);
    return 0;
}
