/* SPDX-License-Identifier: GPL-3.0-or-later
 * u60-usb-headset.c - Zero-dependency USB Type-C Digital Headset (UAC1/UAC2)
 *                     & HID Inline-Button Voice Bridge for U60 Pro
 *
 * Bridges /tmp/u60-voice-pcm.sock (16 kHz / 16-bit LE mono PCM from u60-voiced)
 * directly to any plugged-in USB Audio Class headset (/dev/snd/pcmC{N}D0p & D0c)
 * using raw Linux ALSA kernel ioctls (<sound/asound.h>), with automatic
 * 16 kHz <-> 48 kHz resampling and mono <-> stereo conversion.
 *
 * Also monitors USB HID /dev/input/event* for inline headset buttons
 * (KEY_PLAYPAUSE / KEY_PHONE / KEY_MEDIA) to answer/hangup calls.
 */

#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <sound/asound.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define VOICE_PCM_SOCK   "/tmp/u60-voice-pcm.sock"
#define VOICE_STATE_JSON "/tmp/u60-voice-state.json"
#define BT_STATE_JSON    "/tmp/u60-bt-state.json"
#define HS_STATUS_FILE   "/tmp/u60-usb-headset.status"

#define VOICE_RATE       16000
#define VOICE_FRAME_SAMP 320    /* 20 ms @ 16 kHz */
#define VOICE_FRAME_BYTE (VOICE_FRAME_SAMP * 2)

#ifndef AF_BLUETOOTH
#define AF_BLUETOOTH     31
#endif
#define BTPROTO_SCO      2
#define BTPROTO_RFCOMM   3

typedef struct { uint8_t b[6]; } __attribute__((packed)) bt_bdaddr_t;
struct bt_sockaddr_sco { sa_family_t sco_family; bt_bdaddr_t sco_bdaddr; };
struct bt_sockaddr_rc  { sa_family_t rc_family;  bt_bdaddr_t rc_bdaddr; uint8_t rc_channel; };

static bool parse_bdaddr(const char *str, bt_bdaddr_t *out) {
    unsigned int v[6];
    if (!str || sscanf(str, "%x:%x:%x:%x:%x:%x", &v[5], &v[4], &v[3], &v[2], &v[1], &v[0]) != 6)
        return false;
    for (int i = 0; i < 6; i++) out->b[i] = (uint8_t)v[i];
    return true;
}

static bool find_bt_headset(char *mac_out, size_t mcap, char *name_out, size_t ncap) {
    if (mcap) mac_out[0] = '\0';
    if (ncap) name_out[0] = '\0';
    FILE *f = fopen(BT_STATE_JSON, "r");
    if (!f) return false;
    char buf[2048] = {0};
    size_t n = fread(buf, 1, sizeof(buf) - 1, f);
    fclose(f);
    buf[n] = '\0';

    const char *p = strstr(buf, "\"connected_mac\":\"");
    if (!p) return false;
    p += 17;
    size_t i = 0;
    while (p[i] && p[i] != '"' && i + 1 < mcap) { mac_out[i] = p[i]; i++; }
    mac_out[i] = '\0';
    if (strlen(mac_out) != 17) { mac_out[0] = '\0'; return false; }

    const char *q = strstr(buf, "\"connected_name\":\"");
    if (q && ncap) {
        q += 18;
        size_t j = 0;
        while (q[j] && q[j] != '"' && j + 1 < ncap) { name_out[j] = q[j]; j++; }
        name_out[j] = '\0';
    }
    if (ncap && !name_out[0]) snprintf(name_out, ncap, "%s", mac_out);
    return true;
}

static void write_status_ex(const char *mode, int card, const char *mac, const char *name) {
    char tmp[64];
    snprintf(tmp, sizeof(tmp), "%s.tmp", HS_STATUS_FILE);
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    if (mode && !strcmp(mode, "usb"))
        fprintf(f, "connected=1\nmode=usb\ncard=%d\nname=%s\n", card, name ? name : "USB Headset");
    else if (mode && !strcmp(mode, "bt"))
        fprintf(f, "connected=1\nmode=bt\nmac=%s\nname=%s\n", mac ? mac : "", name ? name : "Bluetooth Headset");
    else
        fprintf(f, "connected=0\nmode=none\n");
    fclose(f);
    rename(tmp, HS_STATUS_FILE);
}

static volatile sig_atomic_t g_stop = 0;
static bool g_verbose = false;

static void on_sig(int sig) {
    (void)sig;
    g_stop = 1;
}

/* -------------------- ALSA Mixer Auto-Unmute & Volume -------------------- */
static void alsa_unmute_card(int card) {
    char ctlpath[64];
    snprintf(ctlpath, sizeof(ctlpath), "/dev/snd/controlC%d", card);
    int fd = open(ctlpath, O_RDWR | O_CLOEXEC);
    if (fd < 0) return;

    struct snd_ctl_elem_list list;
    memset(&list, 0, sizeof(list));
    if (ioctl(fd, SNDRV_CTL_IOCTL_ELEM_LIST, &list) < 0 || list.count == 0) {
        close(fd);
        return;
    }
    unsigned int cnt = list.count > 64 ? 64 : list.count;
    struct snd_ctl_elem_id *ids = calloc(cnt, sizeof(*ids));
    if (!ids) { close(fd); return; }
    list.space = cnt;
    list.pids = ids;
    if (ioctl(fd, SNDRV_CTL_IOCTL_ELEM_LIST, &list) < 0) {
        free(ids);
        close(fd);
        return;
    }

    for (unsigned int i = 0; i < list.used; i++) {
        struct snd_ctl_elem_info info;
        memset(&info, 0, sizeof(info));
        info.id = ids[i];
        if (ioctl(fd, SNDRV_CTL_IOCTL_ELEM_INFO, &info) < 0) continue;
        if (info.id.iface != SNDRV_CTL_ELEM_IFACE_MIXER) continue;

        struct snd_ctl_elem_value val;
        memset(&val, 0, sizeof(val));
        val.id = info.id;

        if (info.type == SNDRV_CTL_ELEM_TYPE_BOOLEAN) {
            /* Unmute Playback & Capture switches */
            for (unsigned int c = 0; c < info.count && c < 8; c++)
                val.value.integer.value[c] = 1;
            int rc = ioctl(fd, SNDRV_CTL_IOCTL_ELEM_WRITE, &val);
            if (g_verbose)
                fprintf(stderr, "[u60-usb-headset] mixer switch \"%s\" -> 1 (rc=%d)\n", (const char *)info.id.name, rc);
        } else if (info.type == SNDRV_CTL_ELEM_TYPE_INTEGER) {
            /* Set Volume to ~85% of range */
            long mn = info.value.integer.min;
            long mx = info.value.integer.max;
            long target = mn + ((mx - mn) * 85) / 100;
            for (unsigned int c = 0; c < info.count && c < 8; c++)
                val.value.integer.value[c] = target;
            int rc = ioctl(fd, SNDRV_CTL_IOCTL_ELEM_WRITE, &val);
            if (g_verbose)
                fprintf(stderr, "[u60-usb-headset] mixer vol \"%s\" [%ld..%ld] -> %ld (rc=%d)\n",
                        (const char *)info.id.name, mn, mx, target, rc);
        }
    }

    free(ids);
    close(fd);
}

static void write_status(bool connected, int card, const char *name) {
    char tmp[64];
    snprintf(tmp, sizeof(tmp), "%s.tmp", HS_STATUS_FILE);
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    if (connected)
        fprintf(f, "connected=1\ncard=%d\nname=%s\n", card, name ? name : "USB Headset");
    else
        fprintf(f, "connected=0\n");
    fclose(f);
    rename(tmp, HS_STATUS_FILE);
}

/* -------------------- Raw Linux ALSA PCM Helper -------------------- */
static void mask_set(struct snd_mask *m, unsigned int bit) {
    m->bits[bit / 32] |= (1u << (bit % 32));
}

static void interval_set(struct snd_interval *iv, unsigned int min_v, unsigned int max_v) {
    iv->min = min_v;
    iv->max = max_v;
    iv->openmin = 0;
    iv->openmax = 0;
    iv->integer = 1;
    iv->empty = 0;
}

static void hw_params_any(struct snd_pcm_hw_params *p) {
    memset(p, 0, sizeof(*p));
    for (int i = 0; i < SNDRV_PCM_HW_PARAM_LAST_MASK - SNDRV_PCM_HW_PARAM_FIRST_MASK + 1; i++)
        memset(p->masks[i].bits, 0xFF, sizeof(p->masks[i].bits));
    for (int i = 0; i < SNDRV_PCM_HW_PARAM_LAST_INTERVAL - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL + 1; i++) {
        p->intervals[i].min = 0;
        p->intervals[i].max = ~0u;
    }
    p->rmask = ~0u;
    p->cmask = 0;
    p->info = ~0u;
}

static void hw_set_mask(struct snd_pcm_hw_params *p, int var, unsigned int val) {
    int idx = var - SNDRV_PCM_HW_PARAM_FIRST_MASK;
    memset(p->masks[idx].bits, 0, sizeof(p->masks[idx].bits));
    mask_set(&p->masks[idx], val);
}

static void hw_set_interval(struct snd_pcm_hw_params *p, int var, unsigned int min_v, unsigned int max_v) {
    int idx = var - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL;
    interval_set(&p->intervals[idx], min_v, max_v);
}

typedef struct {
    int          fd;
    unsigned int rate;
    unsigned int channels;
    unsigned int period_frames;
} alsa_dev_t;

static bool alsa_open_pcm(const char *devpath, bool capture, alsa_dev_t *out) {
    memset(out, 0, sizeof(*out));
    out->fd = -1;

    static const unsigned int rates[] = { 48000, 16000, 44100 };
    static const unsigned int chans_pb[] = { 2, 1 };
    static const unsigned int chans_cp[] = { 1, 2 };
    const unsigned int *chans = capture ? chans_cp : chans_pb;

    for (size_t ri = 0; ri < 3; ri++) {
        for (size_t ci = 0; ci < 2; ci++) {
            int fd = open(devpath, (capture ? O_RDONLY : O_WRONLY) | O_CLOEXEC);
            if (fd < 0) return false;

            unsigned int rate = rates[ri];
            unsigned int ch = chans[ci];
            unsigned int period = (rate * 20) / 1000; /* 20 ms */

            struct snd_pcm_hw_params hw;
            hw_params_any(&hw);
            hw_set_mask(&hw, SNDRV_PCM_HW_PARAM_ACCESS, SNDRV_PCM_ACCESS_RW_INTERLEAVED);
            hw_set_mask(&hw, SNDRV_PCM_HW_PARAM_FORMAT, SNDRV_PCM_FORMAT_S16_LE);
            hw_set_mask(&hw, SNDRV_PCM_HW_PARAM_SUBFORMAT, SNDRV_PCM_SUBFORMAT_STD);
            hw_set_interval(&hw, SNDRV_PCM_HW_PARAM_CHANNELS, ch, ch);
            hw_set_interval(&hw, SNDRV_PCM_HW_PARAM_RATE, rate, rate);
            hw_set_interval(&hw, SNDRV_PCM_HW_PARAM_PERIOD_SIZE, period, period * 2);
            hw_set_interval(&hw, SNDRV_PCM_HW_PARAM_PERIODS, 4, 8);

            if (ioctl(fd, SNDRV_PCM_IOCTL_HW_PARAMS, &hw) < 0) {
                close(fd);
                continue;
            }

            unsigned int got_period = hw.intervals[SNDRV_PCM_HW_PARAM_PERIOD_SIZE - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL].min;
            unsigned int got_buf    = hw.intervals[SNDRV_PCM_HW_PARAM_BUFFER_SIZE - SNDRV_PCM_HW_PARAM_FIRST_INTERVAL].min;

            struct snd_pcm_sw_params sw;
            memset(&sw, 0, sizeof(sw));
            sw.tstamp_mode = SNDRV_PCM_TSTAMP_NONE;
            sw.period_step = 1;
            sw.avail_min = got_period ? got_period : period;
            sw.start_threshold = capture ? 1 : (got_period ? got_period * 2 : period * 2);
            sw.stop_threshold = got_buf ? got_buf : period * 8;
            sw.silence_threshold = 0;
            sw.silence_size = 0;
            sw.boundary = 0x40000000UL;
            (void)ioctl(fd, SNDRV_PCM_IOCTL_SW_PARAMS, &sw);

            if (ioctl(fd, SNDRV_PCM_IOCTL_PREPARE) < 0) {
                close(fd);
                continue;
            }

            out->fd = fd;
            out->rate = rate;
            out->channels = ch;
            out->period_frames = got_period ? got_period : period;
            return true;
        }
    }
    return false;
}

static bool alsa_write_frames(alsa_dev_t *d, const int16_t *buf, unsigned int frames) {
    struct snd_xferi x = { .buf = (void *)buf, .frames = frames };
    if (ioctl(d->fd, SNDRV_PCM_IOCTL_WRITEI_FRAMES, &x) < 0) {
        if (errno == EPIPE || errno == ESTRPIPE) {
            if (ioctl(d->fd, SNDRV_PCM_IOCTL_PREPARE) == 0)
                return ioctl(d->fd, SNDRV_PCM_IOCTL_WRITEI_FRAMES, &x) == 0;
        }
        return false;
    }
    return true;
}

static int alsa_read_frames(alsa_dev_t *d, int16_t *buf, unsigned int frames) {
    struct snd_xferi x = { .buf = (void *)buf, .frames = frames };
    if (ioctl(d->fd, SNDRV_PCM_IOCTL_READI_FRAMES, &x) < 0) {
        if (errno == EPIPE || errno == ESTRPIPE) {
            if (ioctl(d->fd, SNDRV_PCM_IOCTL_PREPARE) == 0 &&
                ioctl(d->fd, SNDRV_PCM_IOCTL_READI_FRAMES, &x) == 0)
                return (int)x.result;
        }
        return -1;
    }
    return (int)x.result;
}

/* -------------------- USB Audio Card Discovery -------------------- */
static int find_usb_audio_card(char *name_out, size_t cap) {
    if (cap) name_out[0] = '\0';
    for (int c = 1; c < 8; c++) {
        char pdev[64], cdev[64], idpath[64];
        snprintf(pdev, sizeof(pdev), "/dev/snd/pcmC%dD0p", c);
        snprintf(cdev, sizeof(cdev), "/dev/snd/pcmC%dD0c", c);
        if (access(pdev, F_OK) == 0) {
            snprintf(idpath, sizeof(idpath), "/sys/class/sound/card%d/id", c);
            FILE *f = fopen(idpath, "r");
            if (f) {
                if (fgets(name_out, (int)cap, f)) {
                    size_t l = strlen(name_out);
                    while (l > 0 && (name_out[l - 1] == '\n' || name_out[l - 1] == '\r')) name_out[--l] = '\0';
                }
                fclose(f);
            }
            if (!name_out[0]) snprintf(name_out, cap, "USB Audio %d", c);
            (void)cdev;
            return c;
        }
    }
    return -1;
}

static bool is_call_active(char *state_out, size_t cap) {
    if (cap) state_out[0] = '\0';
    FILE *f = fopen(VOICE_STATE_JSON, "r");
    if (!f) return false;
    char buf[1024] = {0};
    size_t n = fread(buf, 1, sizeof(buf) - 1, f);
    fclose(f);
    buf[n] = '\0';
    const char *p = strstr(buf, "\"call_state\":\"");
    if (p) {
        p += 14;
    } else {
        p = strstr(buf, "\"state\":\"");
        if (!p) return false;
        p += 9;
    }
    size_t i = 0;
    while (p[i] && p[i] != '"' && i + 1 < cap) {
        state_out[i] = p[i];
        i++;
    }
    state_out[i] = '\0';
    return (!strcmp(state_out, "active") || !strcmp(state_out, "dialing") || !strcmp(state_out, "alerting"));
}

/* -------------------- USB HID Inline Button Thread -------------------- */
static void *hid_button_thread(void *arg) {
    (void)arg;
    while (!g_stop) {
        int fds[8];
        int nfds = 0;
        for (int i = 0; i < 16 && nfds < 8; i++) {
            char spath[96], name[128] = "";
            snprintf(spath, sizeof(spath), "/sys/class/input/event%d/device/name", i);
            FILE *f = fopen(spath, "r");
            if (!f) continue;
            if (fgets(name, sizeof(name), f)) { /* ok */ }
            fclose(f);
            /* Skip built-in touchscreen / power keys */
            if (strstr(name, "touch") || strstr(name, "Touch") || strstr(name, "gpio") ||
                strstr(name, "pmic") || strstr(name, "pon") || strstr(name, "qpnp"))
                continue;
            char dpath[64];
            snprintf(dpath, sizeof(dpath), "/dev/input/event%d", i);
            int fd = open(dpath, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
            if (fd >= 0) fds[nfds++] = fd;
        }

        if (nfds == 0) {
            sleep(2);
            continue;
        }

        struct pollfd pfds[8];
        for (int i = 0; i < nfds; i++) pfds[i] = (struct pollfd){ .fd = fds[i], .events = POLLIN };

        for (int ticks = 0; ticks < 10 && !g_stop; ticks++) {
            int pr = poll(pfds, (nfds_t)nfds, 500);
            if (pr <= 0) continue;
            for (int i = 0; i < nfds; i++) {
                if (pfds[i].revents & (POLLERR | POLLHUP)) { ticks = 10; break; }
                if (!(pfds[i].revents & POLLIN)) continue;
                struct input_event ev;
                while (read(fds[i], &ev, sizeof(ev)) == (ssize_t)sizeof(ev)) {
                    if (ev.type == EV_KEY && ev.value == 1 &&
                        (ev.code == KEY_PLAYPAUSE || ev.code == KEY_PHONE ||
                         ev.code == KEY_MEDIA || ev.code == 226 || ev.code == 164)) {
                        char st[32] = "";
                        is_call_active(st, sizeof(st));
                        if (!strcmp(st, "incoming"))
                            (void)system("/usr/libexec/u60-voiced ctl '{\"cmd\":\"answer\"}' >/dev/null 2>&1");
                        else if (!strcmp(st, "active") || !strcmp(st, "dialing") || !strcmp(st, "alerting"))
                            (void)system("/usr/libexec/u60-voiced ctl '{\"cmd\":\"hangup\"}' >/dev/null 2>&1");
                    }
                }
            }
        }
        for (int i = 0; i < nfds; i++) close(fds[i]);
    }
    return NULL;
}

/* -------------------- Capture Thread (USB Mic -> u60-voiced) -------------------- */
typedef struct {
    alsa_dev_t *cap;
    int         sock_fd;
    volatile bool run;
} cap_ctx_t;

static void *capture_thread(void *arg) {
    cap_ctx_t *ctx = (cap_ctx_t *)arg;
    unsigned int ratio = (ctx->cap->rate == 48000) ? 3 : 1;
    unsigned int frames_20ms = (ctx->cap->rate * 20) / 1000;
    int16_t raw[2048 * 2];
    int16_t out16k[VOICE_FRAME_SAMP];

    while (ctx->run && !g_stop) {
        int got = alsa_read_frames(ctx->cap, raw, frames_20ms);
        if (got <= 0) {
            usleep(10000);
            continue;
        }
        if (ratio == 3) {
            int n_out = got / 3;
            if (n_out > VOICE_FRAME_SAMP) n_out = VOICE_FRAME_SAMP;
            for (int i = 0; i < n_out; i++) {
                int32_t acc = 0;
                for (int k = 0; k < 3; k++) {
                    int idx = (i * 3 + k) * (int)ctx->cap->channels;
                    acc += raw[idx];
                }
                out16k[i] = (int16_t)(acc / 3);
            }
            if (n_out > 0)
                (void)send(ctx->sock_fd, out16k, (size_t)n_out * 2, MSG_NOSIGNAL);
        } else {
            int n_out = (got > VOICE_FRAME_SAMP) ? VOICE_FRAME_SAMP : got;
            for (int i = 0; i < n_out; i++)
                out16k[i] = raw[i * (int)ctx->cap->channels];
            if (n_out > 0)
                (void)send(ctx->sock_fd, out16k, (size_t)n_out * 2, MSG_NOSIGNAL);
        }
    }
    return NULL;
}

/* -------------------- Bluetooth HFP AG RFCOMM Listener Thread -------------------- */
static void *hfp_rfcomm_thread(void *arg) {
    (void)arg;
    while (!g_stop) {
        int srv = socket(AF_BLUETOOTH, SOCK_STREAM | SOCK_CLOEXEC, BTPROTO_RFCOMM);
        if (srv < 0) { sleep(5); continue; }
        struct bt_sockaddr_rc sa;
        memset(&sa, 0, sizeof(sa));
        sa.rc_family = AF_BLUETOOTH;
        sa.rc_channel = 1;
        if (bind(srv, (struct sockaddr *)&sa, sizeof(sa)) < 0 || listen(srv, 1) < 0) {
            close(srv);
            sleep(5);
            continue;
        }
        while (!g_stop) {
            struct pollfd p = { .fd = srv, .events = POLLIN };
            if (poll(&p, 1, 1000) <= 0) continue;
            int cfd = accept(srv, NULL, NULL);
            if (cfd < 0) continue;
            if (g_verbose) fprintf(stderr, "[u60-usb-headset] HFP RFCOMM client connected\n");
            char buf[256];
            while (!g_stop) {
                struct pollfd cp = { .fd = cfd, .events = POLLIN };
                int pr = poll(&cp, 1, 500);
                if (pr == 0) continue;
                if (pr < 0) break;
                ssize_t r = read(cfd, buf, sizeof(buf) - 1);
                if (r <= 0) break;
                buf[r] = '\0';
                const char *resp = "\r\nOK\r\n";
                if (strstr(buf, "AT+BRSF="))      resp = "\r\n+BRSF: 20\r\n\r\nOK\r\n";
                else if (strstr(buf, "AT+CIND=?")) resp = "\r\n+CIND: (\"service\",(0,1)),(\"call\",(0,1)),(\"callsetup\",(0-3))\r\n\r\nOK\r\n";
                else if (strstr(buf, "AT+CIND?"))  resp = "\r\n+CIND: 1,0,0\r\n\r\nOK\r\n";
                else if (strstr(buf, "AT+CHLD=?")) resp = "\r\n+CHLD: (0,1,2)\r\n\r\nOK\r\n";
                else if (strstr(buf, "ATA")) {
                    (void)system("/usr/libexec/u60-voiced ctl '{\"cmd\":\"answer\"}' >/dev/null 2>&1");
                } else if (strstr(buf, "AT+CHUP")) {
                    (void)system("/usr/libexec/u60-voiced ctl '{\"cmd\":\"hangup\"}' >/dev/null 2>&1");
                }
                (void)send(cfd, resp, strlen(resp), MSG_NOSIGNAL);
            }
            close(cfd);
        }
        close(srv);
    }
    return NULL;
}

typedef struct {
    int           sco_fd;
    int           pcm_fd;
    volatile bool run;
} bt_cap_ctx_t;

static void *bt_sco_capture_thread(void *arg) {
    bt_cap_ctx_t *ctx = (bt_cap_ctx_t *)arg;
    int16_t in8k[160];
    int16_t out16k[VOICE_FRAME_SAMP];
    int16_t prev_s = 0;

    while (ctx->run && !g_stop) {
        struct pollfd p = { .fd = ctx->sco_fd, .events = POLLIN };
        int pr = poll(&p, 1, 200);
        if (pr <= 0) continue;
        ssize_t r = recv(ctx->sco_fd, in8k, sizeof(in8k), 0);
        if (r <= 0) break;
        int ns = (int)(r / 2);
        if (ns > 160) ns = 160;
        for (int i = 0; i < ns; i++) {
            int16_t cur = in8k[i];
            out16k[i * 2]     = (int16_t)(((int32_t)prev_s + cur) / 2);
            out16k[i * 2 + 1] = cur;
            prev_s = cur;
        }
        if (ns > 0)
            (void)send(ctx->pcm_fd, out16k, (size_t)(ns * 2 * 2), MSG_NOSIGNAL);
    }
    return NULL;
}

static void run_bt_sco_bridge(const char *bt_mac, int pcm_fd) {
    bt_bdaddr_t bd;
    if (!parse_bdaddr(bt_mac, &bd)) return;

    int sco = socket(AF_BLUETOOTH, SOCK_SEQPACKET | SOCK_CLOEXEC, BTPROTO_SCO);
    if (sco < 0) return;

    struct bt_sockaddr_sco sa;
    memset(&sa, 0, sizeof(sa));
    sa.sco_family = AF_BLUETOOTH;
    sa.sco_bdaddr = bd;
    if (connect(sco, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
        if (g_verbose) fprintf(stderr, "[u60-usb-headset] BT SCO connect %s failed (errno=%d)\n", bt_mac, errno);
        close(sco);
        return;
    }
    if (g_verbose) fprintf(stderr, "[u60-usb-headset] BT SCO bridge active with %s\n", bt_mac);

    bt_cap_ctx_t bctx = { .sco_fd = sco, .pcm_fd = pcm_fd, .run = true };
    pthread_t btid;
    bool btid_ok = (pthread_create(&btid, NULL, bt_sco_capture_thread, &bctx) == 0);

    int16_t in16k[VOICE_FRAME_SAMP];
    int16_t out8k[VOICE_FRAME_SAMP / 2];
    char st[32], cname[64], cur_mac[32], cur_name[64];

    while (!g_stop) {
        struct pollfd p = { .fd = pcm_fd, .events = POLLIN };
        int pr = poll(&p, 1, 300);
        if (pr == 0) {
            /* Auto-switch to USB if Type-C headset gets plugged in, or stop if call/BT ends */
            if (!is_call_active(st, sizeof(st)) || find_usb_audio_card(cname, sizeof(cname)) >= 0 ||
                !find_bt_headset(cur_mac, sizeof(cur_mac), cur_name, sizeof(cur_name)))
                break;
            continue;
        }
        if (pr < 0) { if (errno == EINTR) continue; break; }

        size_t got = 0;
        while (got < sizeof(in16k)) {
            ssize_t r = read(pcm_fd, ((uint8_t *)in16k) + got, sizeof(in16k) - got);
            if (r <= 0) { got = 0; break; }
            got += (size_t)r;
        }
        if (got < sizeof(in16k)) break;

        /* 16 kHz -> 8 kHz 2:1 downsample to CVSD SCO */
        for (int i = 0; i < VOICE_FRAME_SAMP / 2; i++)
            out8k[i] = (int16_t)(((int32_t)in16k[i * 2] + in16k[i * 2 + 1]) / 2);

        /* Send in 48-byte SCO MTU chunks (or full frame) */
        const uint8_t *ptr = (const uint8_t *)out8k;
        size_t rem = sizeof(out8k);
        while (rem > 0) {
            size_t chunk = rem > 48 ? 48 : rem;
            if (send(sco, ptr, chunk, MSG_NOSIGNAL) <= 0) { rem = 1; break; }
            ptr += chunk;
            rem -= chunk;
        }
        if (rem > 0) break;
    }

    bctx.run = false;
    if (btid_ok) pthread_join(btid, NULL);
    close(sco);
}

static int connect_pcm_sock(void) {
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct sockaddr_un un;
    memset(&un, 0, sizeof(un));
    un.sun_family = AF_UNIX;
    snprintf(un.sun_path, sizeof(un.sun_path), "%s", VOICE_PCM_SOCK);
    if (connect(fd, (struct sockaddr *)&un, sizeof(un)) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

int main(int argc, char **argv) {
    bool test_tone = false;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-v") || !strcmp(argv[i], "--verbose")) g_verbose = true;
        else if (!strcmp(argv[i], "--test-tone")) { test_tone = true; g_verbose = true; }
    }

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    signal(SIGPIPE, SIG_IGN);

    if (test_tone) {
        char cname[96] = "";
        int card = find_usb_audio_card(cname, sizeof(cname));
        if (card < 0) { fprintf(stderr, "[u60-usb-headset] No USB audio card found\n"); return 1; }
        alsa_unmute_card(card);
        char pdev[64];
        snprintf(pdev, sizeof(pdev), "/dev/snd/pcmC%dD0p", card);
        alsa_dev_t pb;
        if (!alsa_open_pcm(pdev, false, &pb)) {
            fprintf(stderr, "[u60-usb-headset] Failed to open %s (errno=%d)\n", pdev, errno);
            return 1;
        }
        fprintf(stderr, "[u60-usb-headset] Playing 0.4s 440Hz beep on card%d (%s) rate=%u ch=%u\n",
                card, cname, pb.rate, pb.channels);
        unsigned int frames = (pb.rate * 20) / 1000;
        int16_t buf[2048 * 2];
        for (int f = 0; f < 20; f++) {
            for (unsigned int i = 0; i < frames; i++) {
                /* Simple triangle wave ~440 Hz, moderate volume */
                unsigned int t = (unsigned int)f * frames + i;
                unsigned int period = pb.rate / 440;
                int16_t s = ((t % period) < (period / 2)) ? 5000 : -5000;
                if (pb.channels == 2) { buf[i * 2] = s; buf[i * 2 + 1] = s; }
                else buf[i] = s;
            }
            alsa_write_frames(&pb, buf, frames);
        }
        close(pb.fd);
        return 0;
    }

    write_status_ex("none", -1, NULL, NULL);

    pthread_t hid_tid, hfp_tid;
    if (pthread_create(&hid_tid, NULL, hid_button_thread, NULL) == 0)
        pthread_detach(hid_tid);
    if (pthread_create(&hfp_tid, NULL, hfp_rfcomm_thread, NULL) == 0)
        pthread_detach(hfp_tid);

    int last_mode = 0; /* 0=none, 1=usb, 2=bt */
    int last_card = -1;
    char last_mac[32] = "";
    char card_name[96] = "";
    char bt_mac[32] = "", bt_name[96] = "";

    while (!g_stop) {
        int card = find_usb_audio_card(card_name, sizeof(card_name));
        bool has_bt = (card < 0) && find_bt_headset(bt_mac, sizeof(bt_mac), bt_name, sizeof(bt_name));
        int cur_mode = (card >= 0) ? 1 : (has_bt ? 2 : 0);

        if (cur_mode != last_mode || (cur_mode == 1 && card != last_card) ||
            (cur_mode == 2 && strcmp(bt_mac, last_mac) != 0)) {
            if (cur_mode == 1) {
                alsa_unmute_card(card);
                write_status_ex("usb", card, NULL, card_name);
                last_card = card;
                last_mac[0] = '\0';
            } else if (cur_mode == 2) {
                write_status_ex("bt", -1, bt_mac, bt_name);
                snprintf(last_mac, sizeof(last_mac), "%s", bt_mac);
                last_card = -1;
            } else {
                write_status_ex("none", -1, NULL, NULL);
                last_card = -1;
                last_mac[0] = '\0';
            }
            last_mode = cur_mode;
        }
        if (cur_mode == 0) {
            sleep(1);
            continue;
        }

        char st[32] = "";
        if (!is_call_active(st, sizeof(st))) {
            usleep(300000);
            continue;
        }

        /* Call is active and USB or BT headset is present -> start duplex audio bridge */
        int sfd = connect_pcm_sock();
        if (sfd < 0) {
            usleep(300000);
            continue;
        }

        if (cur_mode == 2) {
            run_bt_sco_bridge(bt_mac, sfd);
            close(sfd);
            usleep(300000);
            continue;
        }

        char pdev[64], cdev[64];
        snprintf(pdev, sizeof(pdev), "/dev/snd/pcmC%dD0p", card);
        snprintf(cdev, sizeof(cdev), "/dev/snd/pcmC%dD0c", card);

        alsa_dev_t pb, cp;
        bool has_pb = alsa_open_pcm(pdev, false, &pb);
        bool has_cp = alsa_open_pcm(cdev, true, &cp);
        if (g_verbose) {
            fprintf(stderr, "[u60-usb-headset] Bridge active: card=%d state=%s pb=%d(%uHz/%uch) cp=%d(%uHz/%uch)\n",
                    card, st, has_pb, pb.rate, pb.channels, has_cp, cp.rate, cp.channels);
        }
        if (!has_pb && !has_cp) {
            close(sfd);
            sleep(1);
            continue;
        }

        cap_ctx_t cctx = { .cap = &cp, .sock_fd = sfd, .run = has_cp };
        pthread_t ctid;
        bool ctid_ok = false;
        if (has_cp && pthread_create(&ctid, NULL, capture_thread, &cctx) == 0)
            ctid_ok = true;

        int16_t in16k[VOICE_FRAME_SAMP];
        int16_t pb_out[VOICE_FRAME_SAMP * 3 * 2];
        int16_t prev_s = 0;

        while (!g_stop) {
            struct pollfd p = { .fd = sfd, .events = POLLIN };
            int pr = poll(&p, 1, 300);
            if (pr == 0) {
                if (!is_call_active(st, sizeof(st)) || find_usb_audio_card(card_name, sizeof(card_name)) != card)
                    break;
                continue;
            }
            if (pr < 0) { if (errno == EINTR) continue; break; }

            size_t got = 0;
            while (got < sizeof(in16k)) {
                ssize_t r = read(sfd, ((uint8_t *)in16k) + got, sizeof(in16k) - got);
                if (r <= 0) { got = 0; break; }
                got += (size_t)r;
            }
            if (got < sizeof(in16k)) break;

            if (has_pb) {
                if (pb.rate == 48000) {
                    /* 16 kHz -> 48 kHz 3x linear interpolation */
                    int w = 0;
                    for (int i = 0; i < VOICE_FRAME_SAMP; i++) {
                        int16_t cur = in16k[i];
                        int16_t s0 = (int16_t)((prev_s * 2 + cur) / 3);
                        int16_t s1 = (int16_t)((prev_s + cur * 2) / 3);
                        int16_t s2 = cur;
                        prev_s = cur;
                        int16_t tri[3] = { s0, s1, s2 };
                        for (int k = 0; k < 3; k++) {
                            if (pb.channels == 2) {
                                pb_out[w++] = tri[k];
                                pb_out[w++] = tri[k];
                            } else {
                                pb_out[w++] = tri[k];
                            }
                        }
                    }
                    if (!alsa_write_frames(&pb, pb_out, VOICE_FRAME_SAMP * 3)) break;
                } else {
                    int w = 0;
                    for (int i = 0; i < VOICE_FRAME_SAMP; i++) {
                        if (pb.channels == 2) {
                            pb_out[w++] = in16k[i];
                            pb_out[w++] = in16k[i];
                        } else {
                            pb_out[w++] = in16k[i];
                        }
                    }
                    if (!alsa_write_frames(&pb, pb_out, VOICE_FRAME_SAMP)) break;
                }
            }
        }

        cctx.run = false;
        if (ctid_ok) pthread_join(ctid, NULL);
        if (has_pb) close(pb.fd);
        if (has_cp) close(cp.fd);
        close(sfd);
    }

    write_status_ex("none", -1, NULL, NULL);
    return 0;
}
