/* SPDX-License-Identifier: GPL-3.0-or-later
 * u60-ims-tap.c - Live Qualcomm DIAG (0x156E LOG_IMS_SIP_MESSAGE_C) tap for U60 Pro (SDX75)
 *
 * Subscribes to Qualcomm MPSS IMS SIP signaling over libdiag.so.1 DCI stream and
 * mirrors every cellular VoNR/VoLTE IMS SIP message onto Linux loopback UDP:
 *   UE (Modem) -> IMS Core : 127.0.0.10:5060 -> 127.0.0.20:5060
 *   IMS Core   -> UE       : 127.0.0.20:5060 -> 127.0.0.10:5060
 * so `sngrep -r -d any` and `tcpdump -i any` capture cellular IMS SIP live alongside LAN SIP.
 */

#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <netinet/in.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#define DIAG_DCI_NO_ERROR 1001
#define LOG_IMS_SIP_MESSAGE_C 0x156E

typedef int (*Diag_LSM_Init_fn)(void *);
typedef int (*Diag_LSM_DeInit_fn)(void);
typedef int (*diag_register_dci_client_fn)(int *, void *, int, void *, void *);
typedef int (*diag_get_dci_support_list_fn)(void *);
typedef int (*diag_release_dci_client_fn)(int *);
typedef int (*diag_register_dci_stream_fn)(void (*log_cb)(unsigned char *, int),
                                           void (*evt_cb)(unsigned char *, int));
typedef int (*diag_log_stream_config_fn)(int client_id, int set_flag,
                                         uint16_t *log_codes, int num_codes);

static volatile sig_atomic_t g_stop = 0;
static int g_sock_ue = -1;
static int g_sock_nw = -1;
static struct sockaddr_in g_addr_ue;
static struct sockaddr_in g_addr_nw;
static bool g_verbose = false;
static FILE *g_pcap_fp = NULL;
static uint64_t g_msg_count = 0;

static void on_sig(int sig) {
    (void)sig;
    g_stop = 1;
}

static inline uint16_t le16(const uint8_t *p) {
    return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}

static void dci_noop_cb(unsigned char *ptr, int len) {
    (void)ptr;
    (void)len;
}

static void dci_evt_cb(unsigned char *ptr, int len) {
    (void)ptr;
    (void)len;
}

static const char *SIP_PREFIXES[] = {
    "SIP/2.0 ", "INVITE ", "REGISTER ", "ACK ", "BYE ", "CANCEL ",
    "OPTIONS ", "PRACK ", "UPDATE ", "SUBSCRIBE ", "NOTIFY ",
    "MESSAGE ", "REFER ", "INFO ", "PUBLISH ", NULL
};

static int find_sip_start(const uint8_t *buf, int len) {
    if (len < 16) return -1;
    int max_scan = len - 12;
    if (max_scan > 160) max_scan = 160;
    for (int i = 0; i < max_scan; i++) {
        uint8_t c = buf[i];
        if (c < 'A' || c > 'Z') continue;
        for (int k = 0; SIP_PREFIXES[k]; k++) {
            size_t plen = strlen(SIP_PREFIXES[k]);
            if (i + (int)plen <= len && memcmp(buf + i, SIP_PREFIXES[k], plen) == 0) {
                return i;
            }
        }
    }
    return -1;
}

/* Determine direction: 0 = UE->NW (TX), 1 = NW->UE (RX) */
static int detect_direction(const uint8_t *payload, int plen, int sip_off) {
    /* In Qualcomm 0x156E v1..v4:
     * v1: ver(1), sip_len(2), seq(2), dir(1) -> payload[5] (0=TX, 1=RX)
     * v2..v4: ver(1) + fields; direction byte (0 or 1) is typically at offset 5 or 6 or 1
     * Check payload[5] if version==1, else check standard 0x156E v2/v3/v4 direction offset. */
    if (plen > 6 && sip_off >= 6) {
        uint8_t ver = payload[0];
        if (ver == 1 && (payload[5] == 0 || payload[5] == 1))
            return payload[5];
        /* On SDX55/65/75 (v2/v3/v4), payload[5] or payload[6] or payload[sip_off-1] often holds direction;
         * Also check payload[1] (sometimes direction is 0/1 right after version). */
        if (ver >= 2 && ver <= 5) {
            /* Standard QTI IMS SIP v2/v3/v4: byte 0=ver, byte 1..2=sip_len, byte 3..4=seq, byte 5=dir */
            if (payload[5] == 0 || payload[5] == 1)
                return payload[5];
        }
    }
    /* Safe fallback: responses starting with SIP/2.0 are usually NW->UE if no header match */
    if (sip_off >= 0 && sip_off + 8 <= plen && memcmp(payload + sip_off, "SIP/2.0 ", 8) == 0)
        return 1;
    return 0;
}

static void write_pcap_hdr(FILE *fp) {
    uint32_t hdr[6] = { 0xa1b2c3d4u, 0x00040002u, 0, 0, 65535u, 101u /* LINKTYPE_RAW */ };
    fwrite(hdr, sizeof(hdr), 1, fp);
    fflush(fp);
}

static uint16_t ipv4_csum(const uint8_t *hdr, int len) {
    uint32_t sum = 0;
    for (int i = 0; i < len; i += 2)
        sum += ((uint32_t)hdr[i] << 8) | hdr[i + 1];
    while (sum >> 16) sum = (sum & 0xffff) + (sum >> 16);
    return (uint16_t)(~sum);
}

static void write_pcap_sip(FILE *fp, int is_rx, const uint8_t *sip, int sip_len) {
    if (!fp || sip_len <= 0 || sip_len > 60000) return;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    uint16_t udp_len = (uint16_t)(8 + sip_len);
    uint16_t ip_len = (uint16_t)(20 + udp_len);
    uint8_t ip[20] = {
        0x45, 0x00, (uint8_t)(ip_len >> 8), (uint8_t)(ip_len & 0xff),
        0x00, 0x00, 0x40, 0x00,
        0x40, 17, 0x00, 0x00,
        127, 0, 0, is_rx ? 20 : 10,
        127, 0, 0, is_rx ? 10 : 20
    };
    uint16_t csum = ipv4_csum(ip, 20);
    ip[10] = (uint8_t)(csum >> 8);
    ip[11] = (uint8_t)(csum & 0xff);
    uint8_t udp[8] = {
        (uint8_t)(5060 >> 8), (uint8_t)(5060 & 0xff),
        (uint8_t)(5060 >> 8), (uint8_t)(5060 & 0xff),
        (uint8_t)(udp_len >> 8), (uint8_t)(udp_len & 0xff),
        0x00, 0x00
    };
    uint32_t rec[4] = {
        (uint32_t)ts.tv_sec,
        (uint32_t)(ts.tv_nsec / 1000),
        (uint32_t)ip_len,
        (uint32_t)ip_len
    };
    fwrite(rec, sizeof(rec), 1, fp);
    fwrite(ip, sizeof(ip), 1, fp);
    fwrite(udp, sizeof(udp), 1, fp);
    fwrite(sip, 1, (size_t)sip_len, fp);
    fflush(fp);
}

static void handle_ims_sip_record(const uint8_t *raw, uint16_t item_len) {
    if (item_len <= 12) return;
    const uint8_t *payload = raw + 12;
    int plen = (int)item_len - 12;

    int sip_off = find_sip_start(payload, plen);
    if (sip_off < 0) {
        if (g_verbose) {
            fprintf(stderr, "[u60-ims-tap] 0x156E len=%d (no SIP prefix found, first16=", plen);
            for (int i = 0; i < plen && i < 16; i++) fprintf(stderr, "%02x", payload[i]);
            fprintf(stderr, ")\n");
        }
        return;
    }

    const uint8_t *sip = payload + sip_off;
    int sip_len = plen - sip_off;
    /* Trim trailing NUL padding if present */
    while (sip_len > 0 && sip[sip_len - 1] == 0) sip_len--;
    if (sip_len < 12) return;

    int is_rx = detect_direction(payload, plen, sip_off);
    g_msg_count++;

    if (g_verbose) {
        char line[96];
        int n = 0;
        while (n < sip_len && n < (int)sizeof(line) - 1 && sip[n] != '\r' && sip[n] != '\n') {
            line[n] = (char)sip[n];
            n++;
        }
        line[n] = '\0';
        fprintf(stderr, "[u60-ims-tap] #%llu %s (ver=%u off=%d len=%d hdr=",
                (unsigned long long)g_msg_count, is_rx ? "IMS->UE" : "UE->IMS",
                payload[0], sip_off, sip_len);
        for (int i = 0; i < sip_off && i < 16; i++) fprintf(stderr, "%02x", payload[i]);
        fprintf(stderr, ") %s\n", line);
    }

    if (g_sock_ue >= 0 && g_sock_nw >= 0) {
        int s = is_rx ? g_sock_nw : g_sock_ue;
        const struct sockaddr_in *dst = is_rx ? &g_addr_ue : &g_addr_nw;
        (void)sendto(s, sip, (size_t)sip_len, MSG_DONTWAIT,
                     (const struct sockaddr *)dst, sizeof(*dst));
    }

    if (g_pcap_fp) {
        write_pcap_sip(g_pcap_fp, is_rx, sip, sip_len);
    }
}

static void dci_log_cb(unsigned char *buf, int len) {
    if (g_stop || !buf || len < 12) return;
    const uint8_t *p = buf;
    size_t rem = (size_t)len;
    while (rem >= 12) {
        const uint8_t *raw = NULL;
        size_t adv = 0;
        uint16_t item_len = le16(p);
        uint16_t log_id = le16(p + 2);
        if (item_len >= 12 && item_len <= rem && log_id == LOG_IMS_SIP_MESSAGE_C) {
            raw = p;
            adv = item_len;
        } else if (rem >= 16 && p[0] == 0x10) {
            uint16_t inner_len = le16(p + 4);
            uint16_t inner_id = le16(p + 6);
            if (inner_len >= 12 && (size_t)inner_len + 4u <= rem && inner_id == LOG_IMS_SIP_MESSAGE_C) {
                raw = p + 4;
                item_len = inner_len;
                log_id = inner_id;
                adv = (size_t)inner_len + 4u;
            }
        }
        if (!adv || !raw) break;
        handle_ims_sip_record(raw, item_len);
        p += adv;
        rem -= adv;
    }
}

static int make_lo_udp(const char *ip, uint16_t port, struct sockaddr_in *out) {
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) return -1;
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    memset(out, 0, sizeof(*out));
    out->sin_family = AF_INET;
    out->sin_port = htons(port);
    inet_pton(AF_INET, ip, &out->sin_addr);
    if (bind(fd, (struct sockaddr *)out, sizeof(*out)) < 0) {
        close(fd);
        return -1;
    }
    return fd;
}

int main(int argc, char **argv) {
    const char *pcap_path = NULL;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-v") || !strcmp(argv[i], "--verbose")) {
            g_verbose = true;
        } else if ((!strcmp(argv[i], "-w") || !strcmp(argv[i], "--pcap")) && i + 1 < argc) {
            pcap_path = argv[++i];
        } else if (!strcmp(argv[i], "-h") || !strcmp(argv[i], "--help")) {
            fprintf(stderr, "Usage: %s [-v] [-w /tmp/ims-sip.pcap]\n", argv[0]);
            return 0;
        }
    }

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);

    g_sock_ue = make_lo_udp("127.0.0.10", 5060, &g_addr_ue);
    g_sock_nw = make_lo_udp("127.0.0.20", 5060, &g_addr_nw);
    if (g_sock_ue < 0 || g_sock_nw < 0) {
        fprintf(stderr, "[u60-ims-tap] WARN: loopback UDP mirror bind failed (%s); pcap/verbose only\n", strerror(errno));
    }

    if (pcap_path) {
        g_pcap_fp = fopen(pcap_path, "wb");
        if (!g_pcap_fp) {
            fprintf(stderr, "[u60-ims-tap] ERROR: cannot open %s: %s\n", pcap_path, strerror(errno));
            return 1;
        }
        write_pcap_hdr(g_pcap_fp);
    }

    void *dh = dlopen("libdiag.so.1", RTLD_NOW | RTLD_GLOBAL);
    if (!dh) dh = dlopen("/proc/1/root/usr/lib/libdiag.so.1", RTLD_NOW | RTLD_GLOBAL);
    if (!dh) {
        fprintf(stderr, "[u60-ims-tap] ERROR: dlopen(libdiag.so.1) failed: %s\n", dlerror());
        fprintf(stderr, "Hint: run with LD_LIBRARY_PATH=/proc/1/root/usr/lib:/proc/1/root/lib\n");
        return 1;
    }

    Diag_LSM_Init_fn pInit = (Diag_LSM_Init_fn)dlsym(dh, "Diag_LSM_Init");
    Diag_LSM_DeInit_fn pDeInit = (Diag_LSM_DeInit_fn)dlsym(dh, "Diag_LSM_DeInit");
    diag_register_dci_client_fn pRegDci = (diag_register_dci_client_fn)dlsym(dh, "diag_register_dci_client");
    diag_get_dci_support_list_fn pListDci = (diag_get_dci_support_list_fn)dlsym(dh, "diag_get_dci_support_list");
    diag_release_dci_client_fn pRelDci = (diag_release_dci_client_fn)dlsym(dh, "diag_release_dci_client");
    diag_register_dci_stream_fn pRegStream = (diag_register_dci_stream_fn)dlsym(dh, "diag_register_dci_stream");
    diag_log_stream_config_fn pLogCfg = (diag_log_stream_config_fn)dlsym(dh, "diag_log_stream_config");

    if (!pInit || !pDeInit || !pRegDci || !pListDci || !pRelDci || !pRegStream || !pLogCfg) {
        fprintf(stderr, "[u60-ims-tap] ERROR: missing libdiag symbols\n");
        return 1;
    }

    if (!pInit(NULL)) {
        fprintf(stderr, "[u60-ims-tap] ERROR: Diag_LSM_Init failed (is diag-router running?)\n");
        return 1;
    }

    int client_id = 0;
    uint8_t reg_buf[256] = {0}, sig_buf[128] = {0};
    if (pRegDci(&client_id, reg_buf, 0, sig_buf, (void *)dci_noop_cb) != DIAG_DCI_NO_ERROR) {
        fprintf(stderr, "[u60-ims-tap] ERROR: diag_register_dci_client failed\n");
        pDeInit();
        return 1;
    }
    if (pListDci(reg_buf) != DIAG_DCI_NO_ERROR) {
        fprintf(stderr, "[u60-ims-tap] ERROR: diag_get_dci_support_list failed\n");
        pRelDci(&client_id);
        pDeInit();
        return 1;
    }
    if (pRegStream(dci_log_cb, dci_evt_cb) != DIAG_DCI_NO_ERROR) {
        fprintf(stderr, "[u60-ims-tap] ERROR: diag_register_dci_stream failed\n");
        pRelDci(&client_id);
        pDeInit();
        return 1;
    }

    uint16_t codes[1] = { LOG_IMS_SIP_MESSAGE_C };
    if (pLogCfg(client_id, 1, codes, 1) != DIAG_DCI_NO_ERROR) {
        fprintf(stderr, "[u60-ims-tap] ERROR: diag_log_stream_config(0x156E) failed\n");
        pRelDci(&client_id);
        pDeInit();
        return 1;
    }

    if (g_verbose) {
        fprintf(stderr, "[u60-ims-tap] Subscribed to DIAG 0x156E (VoNR/VoLTE IMS SIP). Mirroring on 127.0.0.10:5060 <-> 127.0.0.20:5060...\n");
    }

    /* Drain loopback sockets so RX buffers never fill while waiting for signal */
    struct pollfd pfds[2];
    int npfds = 0;
    if (g_sock_ue >= 0) { pfds[npfds].fd = g_sock_ue; pfds[npfds].events = POLLIN; npfds++; }
    if (g_sock_nw >= 0) { pfds[npfds].fd = g_sock_nw; pfds[npfds].events = POLLIN; npfds++; }
    uint8_t drain[4096];

    while (!g_stop) {
        if (npfds > 0) {
            int r = poll(pfds, (nfds_t)npfds, 200);
            if (r > 0) {
                for (int i = 0; i < npfds; i++) {
                    if (pfds[i].revents & POLLIN) {
                        while (recv(pfds[i].fd, drain, sizeof(drain), MSG_DONTWAIT) > 0) {}
                    }
                }
            }
        } else {
            usleep(200000);
        }
    }

    pLogCfg(client_id, 0, codes, 1);
    pRelDci(&client_id);
    pDeInit();
    if (g_pcap_fp) fclose(g_pcap_fp);
    if (g_sock_ue >= 0) close(g_sock_ue);
    if (g_sock_nw >= 0) close(g_sock_nw);
    return 0;
}
