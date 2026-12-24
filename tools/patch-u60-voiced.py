#!/usr/bin/env python3
"""Patch src/u60-voiced.c to expose a root-only Unix domain socket
/tmp/u60-voice-pcm.sock for zero-latency 16 kHz / 16-bit mono PCM bridging
to a local USB Type-C headset daemon (u60-usb-headset).
"""
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text("utf-8")

if "VOICE_PCM_SOCK_PATH" in s:
    print("u60-voiced.c already patched, skipping.")
    sys.exit(0)

# 1. Add socket path macro + local PCM bridge thread right before ws_broadcast_pcm
anchor1 = "static void ws_broadcast_pcm(const uint8_t *pcm_bytes, size_t len) {"
assert anchor1 in s, "missing ws_broadcast_pcm anchor"

inject1 = """#define VOICE_PCM_SOCK_PATH "/tmp/u60-voice-pcm.sock"
static pthread_mutex_t g_local_pcm_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_local_pcm_fd = -1;

static void *local_pcm_bridge_thread(void *arg) {
    (void)arg;
    unlink(VOICE_PCM_SOCK_PATH);
    int srv = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (srv < 0) return NULL;
    struct sockaddr_un un;
    memset(&un, 0, sizeof(un));
    un.sun_family = AF_UNIX;
    snprintf(un.sun_path, sizeof(un.sun_path), "%s", VOICE_PCM_SOCK_PATH);
    if (bind(srv, (struct sockaddr *)&un, sizeof(un)) != 0 || listen(srv, 2) != 0) {
        close(srv);
        return NULL;
    }
    chmod(VOICE_PCM_SOCK_PATH, 0600);

    while (!g_stop) {
        struct pollfd pfd = { .fd = srv, .events = POLLIN };
        if (poll(&pfd, 1, 500) <= 0) continue;
        int cfd = accept(srv, NULL, NULL);
        if (cfd < 0) continue;
        fcntl(cfd, F_SETFD, FD_CLOEXEC);

        pthread_mutex_lock(&g_local_pcm_lock);
        if (g_local_pcm_fd >= 0) close(g_local_pcm_fd);
        g_local_pcm_fd = cfd;
        pthread_mutex_unlock(&g_local_pcm_lock);

        int16_t buf[PCM_FRAME_SAMPLES];
        size_t got = 0;
        while (!g_stop) {
            struct pollfd cp = { .fd = cfd, .events = POLLIN };
            int pr = poll(&cp, 1, 500);
            if (pr == 0) continue;
            if (pr < 0) { if (errno == EINTR) continue; break; }
            ssize_t r = read(cfd, ((uint8_t *)buf) + got, sizeof(buf) - got);
            if (r <= 0) break;
            got += (size_t)r;
            if (got >= sizeof(buf)) {
                ul_ring_push(buf, PCM_FRAME_SAMPLES);
                got = 0;
            }
        }

        pthread_mutex_lock(&g_local_pcm_lock);
        if (g_local_pcm_fd == cfd) g_local_pcm_fd = -1;
        pthread_mutex_unlock(&g_local_pcm_lock);
        close(cfd);
    }

    close(srv);
    unlink(VOICE_PCM_SOCK_PATH);
    return NULL;
}

static void ws_broadcast_pcm(const uint8_t *pcm_bytes, size_t len) {
    pthread_mutex_lock(&g_local_pcm_lock);
    if (g_local_pcm_fd >= 0) {
        ssize_t w = send(g_local_pcm_fd, pcm_bytes, len, MSG_DONTWAIT | MSG_NOSIGNAL);
        (void)w;
    }
    pthread_mutex_unlock(&g_local_pcm_lock);"""

s = s.replace(anchor1, inject1, 1)

# 2. Spawn local_pcm_bridge_thread right after binding VOICE_SOCK_PATH in main()
anchor2 = "    int https_fd = g_tls.ready ? bind_tcp_listener(443, false) : -1;"
assert anchor2 in s, "missing https_fd anchor in main()"
inject2 = """    {
        pthread_t lp_tid;
        if (pthread_create(&lp_tid, NULL, local_pcm_bridge_thread, NULL) == 0)
            pthread_detach(lp_tid);
    }
""" + anchor2
s = s.replace(anchor2, inject2, 1)

p.write_text(s, "utf-8")
print("Successfully patched", p)
