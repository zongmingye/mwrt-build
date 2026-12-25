#!/usr/bin/env python3
"""Patch native-screen/src/ui_main.c to add:
1. Top-priority SIM Quick Confirm (STK/QMI_CAT) modal with masked numeric PIN keypad
   connected via /tmp/u60-stk-cat.sock (wake-on-event, zero password persistence).
2. Incoming SMS popup modal (with highlighted verification code & wrapped Chinese body).
"""
import re
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text("utf-8")

if "ACT_STK_OK" in s:
    print("ui_main.c already patched, skipping.")
    sys.exit(0)

# 1. Add sys/un.h include
inc_anchor = "#include <sys/socket.h>"
assert inc_anchor in s, "missing sys/socket.h anchor"
s = s.replace(inc_anchor, inc_anchor + "\n#include <sys/un.h>\n#include \"json.h\"", 1)

# 1b. Add SUB_STK & SUB_DIALER enum values (resilient to new upstream SUB_* items)
m_sub = re.search(r"(SUB_LATENCY\s*=\s*22,[\s\S]*?)(\n\};)", s)
assert m_sub, "missing SUB_LATENCY enum block"
s = s[:m_sub.start(2)] + "\n    SUB_STK        = 98,\n    SUB_DIALER     = 99," + s[m_sub.start(2):]

# 2. Add new ACT_* enum values (resilient to new upstream ACT_* items)
m_act = re.search(r"(ACT_CHPROBE_SELECT_CH,[\s\S]*?)(\n\};)", s)
assert m_act, "missing ACT enum block"
s = s[:m_act.start(2)] + """
    ACT_STK_DIGIT,
    ACT_STK_DEL,
    ACT_STK_CLR,
    ACT_STK_OK,
    ACT_STK_CANCEL,
    ACT_STK_ITEM,
    ACT_STK_PAGE,
    ACT_STK_MENU_SEL,
    ACT_SMS_POPUP_CLOSE,
    ACT_SMS_POPUP_OPEN,
    ACT_SMS_POPUP_DEL,
    ACT_SMS_BATCH_TOGGLE,
    ACT_SMS_BATCH_ITEM,
    ACT_SMS_BATCH_SELALL,
    ACT_SMS_BATCH_DEL,
    ACT_SMS_BATCH_DELALL,
    ACT_DIAL_CHAR,
    ACT_DIAL_DEL,
    ACT_DIAL_CLR,
    ACT_DIAL_CALL,
    ACT_VOICE_DTMF_TOGGLE,
    ACT_VOICE_DTMF_KEY,""" + s[m_act.start(2):]

# 3. Extend ui_nav_t with STK modal + SMS popup state
nav_anchor = "    char     toast[96];\n    uint32_t toast_until;\n} ui_nav_t;"
assert nav_anchor in s, "missing ui_nav_t anchor"
s = s.replace(nav_anchor, """    char     toast[96];
    uint32_t toast_until;
    /* SIM Quick Confirm (STK / QMI_CAT) modal state */
    int      stk_open;
    int      stk_cmd;       /* 0x21=DISPLAY_TEXT, 0x22=GET_INKEY, 0x23=GET_INPUT, 0x24=SELECT_ITEM */
    int      stk_min;
    int      stk_max;
    int      stk_hide;
    int      stk_yesno;
    uint32_t stk_deadline;
    char     stk_text[512];
    char     stk_pin[24];
    int      stk_page;
    int      stk_item_cnt;
    int      stk_item_ids[16];
    char     stk_item_labels[16][64];
    /* Incoming SMS popup modal state */
    int      sms_popup_open;
    uint32_t sms_popup_until;
    char     sms_popup_seen_id[24];
    /* Voice Dialpad state */
    char     dial_num[32];
} ui_nav_t;

static int usb_headset_connected(char *name_out, size_t cap)
{
    if (name_out && cap) name_out[0] = '\\0';
    FILE *f = fopen("/tmp/u60-usb-headset.status", "r");
    if (!f) return 0;
    char line[128];
    int conn = 0;
    while (fgets(line, sizeof(line), f)) {
        if (!strncmp(line, "connected=1", 11)) conn = 1;
        else if (name_out && cap && !strncmp(line, "name=", 5)) {
            snprintf(name_out, cap, "%s", line + 5);
            size_t l = strlen(name_out);
            while (l > 0 && (name_out[l - 1] == '\\n' || name_out[l - 1] == '\\r')) name_out[--l] = '\\0';
        }
    }
    fclose(f);
    return conn;
}

static void voice_dial_async(const char *num)
{
    if (!num || !*num) return;
    char clean[32];
    size_t j = 0;
    for (size_t i = 0; num[i] && j + 1 < sizeof(clean); i++) {
        char c = num[i];
        if ((c >= '0' && c <= '9') || c == '*' || c == '#' || c == '+')
            clean[j++] = c;
    }
    clean[j] = '\\0';
    if (!clean[0]) return;
    pid_t pid = fork();
    if (pid == 0) {
        char req[96];
        snprintf(req, sizeof(req), "{\\"cmd\\":\\"dial\\",\\"number\\":\\"%s\\"}", clean);
        execl("/usr/libexec/u60-voiced", "u60-voiced", "ctl", req, (char *)NULL);
        _exit(127);
    }
}

static int  g_call_dtmf_open = 0;
static char g_call_dtmf_buf[24] = "";

static int      g_sms_batch_mode = 0;
static uint64_t g_sms_sel_mask = 0;
static uint32_t g_sms_delall_confirm_until = 0;
static uint32_t g_sms_refresh_at = 0;

static void sms_delete_ids_async(const char *ids)
{
    if (!ids || !*ids) return;
    /* Sanitize: allow only [a-z0-9:,] or "all" */
    char clean[512];
    size_t j = 0;
    for (size_t i = 0; ids[i] && j + 1 < sizeof(clean); i++) {
        char c = ids[i];
        if ((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || c == ':' || c == ',')
            clean[j++] = c;
    }
    clean[j] = '\\0';
    if (!clean[0]) return;
    pid_t pid = fork();
    if (pid == 0) {
        execl("/usr/bin/u60-ctl", "u60-ctl", "sms-delete", clean, (char *)NULL);
        _exit(127);
    }
}

static void voice_dtmf_async(char digit)
{
    if (!((digit >= '0' && digit <= '9') || digit == '*' || digit == '#')) return;
    pid_t pid = fork();
    if (pid == 0) {
        char req[48];
        snprintf(req, sizeof(req), "{\\"cmd\\":\\"dtmf\\",\\"digit\\":\\"%c\\"}", digit);
        execl("/usr/libexec/u60-voiced", "u60-voiced", "ctl", req, (char *)NULL);
        _exit(127);
    }
}

static int draw_sub_dialer(gfx_ctx_t *g, const u60_state_t *s, const ui_nav_t *nv, const gfx_theme_t *th);
static int draw_sub_stk(gfx_ctx_t *g, const u60_state_t *s, const gfx_theme_t *th);

static int g_stk_fd = -1;

static void stk_try_connect(void)
{
    if (g_stk_fd >= 0) return;
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) return;
    struct sockaddr_un sa;
    memset(&sa, 0, sizeof(sa));
    sa.sun_family = AF_UNIX;
    strncpy(sa.sun_path, "/tmp/u60-stk-cat.sock", sizeof(sa.sun_path) - 1);
    if (connect(fd, (struct sockaddr *)&sa, sizeof(sa)) < 0) {
        close(fd);
        return;
    }
    g_stk_fd = fd;
}

static void stk_send_reply(const char *msg)
{
    if (g_stk_fd >= 0 && msg) {
        (void)write(g_stk_fd, msg, strlen(msg));
    }
}

static int stk_poll_read(ui_nav_t *nv, uint32_t now_ms)
{
    if (g_stk_fd < 0) return 0;
    char buf[2048];
    ssize_t n = read(g_stk_fd, buf, sizeof(buf) - 1);
    if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
        close(g_stk_fd);
        g_stk_fd = -1;
        return 0;
    }
    if (n <= 0) return 0;
    buf[n] = '\\0';
    /* Parse last complete JSON line */
    char *line = buf;
    char *nl = strrchr(buf, '\\n');
    if (nl) *nl = '\\0';
    char *prev = strrchr(buf, '\\n');
    if (prev) line = prev + 1;

    char act_str[16] = "";
    if (!json_get(line, "active", act_str, sizeof(act_str))) return 0;
    if (strcmp(act_str, "true") != 0) {
        int was = nv->stk_open;
        nv->stk_open = 0;
        memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
        return was ? 1 : 0;
    }
    nv->stk_open = 1;
    nv->stk_cmd = (int)json_get_int(line, "cmd", 0x21);
    nv->stk_min = (int)json_get_int(line, "min", 0);
    nv->stk_max = (int)json_get_int(line, "max", 16);
    if (nv->stk_max <= 0 || nv->stk_max > 20) nv->stk_max = 16;
    char btmp[16] = "";
    nv->stk_hide  = (json_get(line, "hide", btmp, sizeof(btmp)) && strcmp(btmp, "true") == 0);
    nv->stk_yesno = (json_get(line, "yesno", btmp, sizeof(btmp)) && strcmp(btmp, "true") == 0);
    nv->stk_deadline = now_ms + 55000;
    memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
    if (!json_get(line, "text", nv->stk_text, sizeof(nv->stk_text)))
        snprintf(nv->stk_text, sizeof(nv->stk_text), "SIM 快捷确认");
    /* Parse optional items array for SELECT_ITEM (0x24), up to 16 items */
    nv->stk_page = 0;
    nv->stk_item_cnt = 0;
    const char *it = strstr(line, "\\"items\\":[");
    if (it) {
        const char *q = it + 9;
        while (*q && *q != ']' && nv->stk_item_cnt < 16) {
            const char *obj = strchr(q, '{');
            if (!obj) break;
            const char *end = strchr(obj, '}');
            if (!end) break;
            char seg[160];
            size_t slen = (size_t)(end - obj + 1);
            if (slen >= sizeof(seg)) slen = sizeof(seg) - 1;
            memcpy(seg, obj, slen);
            seg[slen] = '\\0';
            int id = (int)json_get_int(seg, "id", 0);
            char lbl[64] = "";
            if (id > 0 && json_get(seg, "label", lbl, sizeof(lbl))) {
                nv->stk_item_ids[nv->stk_item_cnt] = id;
                snprintf(nv->stk_item_labels[nv->stk_item_cnt], 64, "%s", lbl);
                nv->stk_item_cnt++;
            }
            q = end + 1;
        }
    }
    return 2; /* 2 = newly opened STK prompt -> wake screen! */
}""", 1)

# 4. Add draw_sms_popup_modal() and draw_stk_modal() right before draw_qr_modal()
draw_anchor = "static void draw_qr_modal(gfx_ctx_t *g, const u60_state_t *s, const ui_nav_t *nv, const gfx_theme_t *th)"
assert draw_anchor in s, "missing draw_qr_modal anchor"
s = s.replace(draw_anchor, """static void extract_sms_code_fallback(const char *text, char *out, size_t cap)
{
    out[0] = '\\0';
    if (!text || !*text || cap < 10) return;
    if (!strstr(text, "验证码") && !strstr(text, "校验码") && !strstr(text, "动态码") &&
        !strstr(text, "确认码") && !strstr(text, "口令") && !strstr(text, "code") && !strstr(text, "Code"))
        return;
    const char *p = text;
    while (*p) {
        if (*p >= '0' && *p <= '9') {
            const char *st = p;
            while (*p >= '0' && *p <= '9') p++;
            size_t len = (size_t)(p - st);
            if (len >= 4 && len <= 8 && len < cap) {
                memcpy(out, st, len);
                out[len] = '\\0';
                return;
            }
        } else {
            p++;
        }
    }
}

static void draw_sms_popup_modal(gfx_ctx_t *g, const u60_state_t *s, const ui_nav_t *nv,
                                 uint32_t now_ms, const gfx_theme_t *th)
{
    gfx_set_offset(g, 0, 0);
    gfx_reset_clip(g);
    gfx_fill_rect(g, 0, 0, GFX_W, GFX_H, RGB(4, 6, 14), 210);
    gfx_hit_clear(g);
    gfx_hit_add(g, 0, 0, GFX_W, GFX_H, ACT_SMS_POPUP_CLOSE, 0);

    gfx_glass_card(g, 12, 54, 296, 372, 20, 1);
    gfx_hit_add(g, 12, 54, 296, 372, ACT_NONE, 0);

    const u60_sms_t *m = (s->sms_n > 0) ? &s->sms[0] : NULL;
    const char *sender = (m && m->sender[0]) ? m->sender : (s->sms_latest_sender[0] ? s->sms_latest_sender : "新短信");
    const char *body   = (m && m->text[0]) ? m->text : (s->sms_latest_text[0] ? s->sms_latest_text : "正在读取最新短信内容...");
    char code_buf[16] = "";
    if (m && m->code[0]) snprintf(code_buf, sizeof(code_buf), "%s", m->code);
    else extract_sms_code_fallback(body, code_buf, sizeof(code_buf));

    gfx_text_vcenter(g, FONT_UI, 15, 26, 78, "收到新短信", th->accent, 255, ALIGN_LEFT);
    uint32_t rem_s = ms_before(now_ms, nv->sms_popup_until) ? ((nv->sms_popup_until - now_ms + 999) / 1000) : 0;
    char tbuf[24];
    snprintf(tbuf, sizeof(tbuf), "%us", (unsigned)rem_s);
    gfx_text_vcenter(g, FONT_UI, 12, 294, 78, tbuf, th->txt_muted, 220, ALIGN_RIGHT);

    gfx_text_vcenter(g, FONT_UI, 14, 26, 104, sender, th->txt_main, 255, ALIGN_LEFT);
    if (m && m->time[0])
        gfx_text_vcenter(g, FONT_UI, 11, 294, 104, m->time + (strlen(m->time) > 11 ? 11 : 0), th->txt_sub, 210, ALIGN_RIGHT);

    int text_y = 130;
    if (code_buf[0]) {
        gfx_round_rect(g, 22, 120, 276, 56, 14, RGB(12, 28, 56), 240, RGB(255, 204, 0), 225);
        gfx_text_vcenter(g, FONT_UI, 34, 160, 148, code_buf, RGB(255, 214, 10), 255, ALIGN_CENTER);
        text_y = 194;
    }

    char wlines[10][128];
    int max_lines = code_buf[0] ? 7 : 9;
    int nl = utf8_wrap_lines(body, FONT_UI, 13, 268, wlines, max_lines);
    for (int i = 0; i < nl; i++) {
        gfx_text_vcenter(g, FONT_UI, 13, 26, text_y + i * 22, wlines[i], th->txt_main, 240, ALIGN_LEFT);
    }

    /* Bottom buttons: 关闭 / 删除 / 查看全部 */
    gfx_round_rect(g, 20, 368, 82, 42, 14, RGB(30, 41, 59), 235, th->txt_sub, 90);
    gfx_text_vcenter(g, FONT_UI, 14, 61, 389, "关闭", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 20, 368, 82, 42, ACT_SMS_POPUP_CLOSE, 0);

    gfx_round_rect(g, 110, 368, 82, 42, 14, RGB(220, 38, 38), 235, RGB(255, 255, 255), 45);
    gfx_text_vcenter(g, FONT_UI, 14, 151, 389, "删除", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 110, 368, 82, 42, ACT_SMS_POPUP_DEL, 0);

    gfx_round_rect(g, 200, 368, 100, 42, 14, th->accent, 235, th->accent, 255);
    gfx_text_vcenter(g, FONT_UI, 14, 250, 389, "查看全部", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 200, 368, 100, 42, ACT_SMS_POPUP_OPEN, 0);
}

static void draw_stk_modal(gfx_ctx_t *g, const ui_nav_t *nv, uint32_t now_ms, const gfx_theme_t *th)
{
    gfx_set_offset(g, 0, 0);
    gfx_reset_clip(g);
    gfx_fill_rect(g, 0, 0, GFX_W, GFX_H, RGB(4, 6, 14), 235);
    gfx_hit_clear(g);

    gfx_glass_card(g, 8, 14, 304, 452, 20, 1);

    /* Extract embedded dynamic/message verification code if present */
    char code_buf[16] = "";
    extract_sms_code_fallback(nv->stk_text, code_buf, sizeof(code_buf));

    const char *title = "SIM 快捷确认";
    if (nv->stk_cmd == 0x23) {
        if (code_buf[0])      title = "SIM 动态口令认证";
        else if (nv->stk_hide) title = "SIM 固定口令认证";
        else                   title = "SIM 口令输入";
    } else if (nv->stk_cmd == 0x24) {
        title = "SIM 卡菜单";
    } else {
        title = code_buf[0] ? "SIM 消息认证" : "SIM 一键认证";
    }

    /* Header + countdown */
    gfx_text_vcenter(g, FONT_UI, 15, 22, 34, title, th->accent, 255, ALIGN_LEFT);
    uint32_t rem_s = ms_before(now_ms, nv->stk_deadline) ? ((nv->stk_deadline - now_ms + 999) / 1000) : 0;
    char tbuf[24];
    snprintf(tbuf, sizeof(tbuf), "%us", (unsigned)rem_s);
    gfx_text_vcenter(g, FONT_UI, 12, 298, 34, tbuf, th->txt_muted, 230, ALIGN_RIGHT);

    char wlines[10][128];
    if (nv->stk_cmd == 0x23) {
        /* Mode 3 (动态口令认证) or Mode 4 (固定口令认证) */
        if (code_buf[0]) {
            /* Highlighted dynamic code pill right above the prompt & input box */
            gfx_round_rect(g, 22, 50, 276, 38, 12, RGB(12, 28, 56), 240, RGB(255, 204, 0), 225);
            gfx_text_vcenter(g, FONT_UI, 26, 160, 69, code_buf, RGB(255, 214, 10), 255, ALIGN_CENTER);
            int nl = utf8_wrap_lines(nv->stk_text, FONT_UI, 11, 276, wlines, 2);
            for (int i = 0; i < nl; i++)
                gfx_text_vcenter(g, FONT_UI, 11, 22, 98 + i * 15, wlines[i], th->txt_sub, 235, ALIGN_LEFT);
        } else {
            /* Fixed password / general GET_INPUT: up to 4 compact lines */
            int nl = utf8_wrap_lines(nv->stk_text, FONT_UI, 12, 276, wlines, 4);
            for (int i = 0; i < nl; i++)
                gfx_text_vcenter(g, FONT_UI, 12, 22, 56 + i * 17, wlines[i], th->txt_main, 245, ALIGN_LEFT);
        }

        /* Password / OTP input box + length indicator */
        int plen = (int)strlen(nv->stk_pin);
        int ok_ready = (plen >= nv->stk_min);
        gfx_round_rect(g, 22, 126, 276, 38, 12, RGB(15, 23, 42), 240, ok_ready ? th->accent : th->txt_sub, 195);
        if (plen == 0) {
            char hint[48];
            if (nv->stk_min > 0 && nv->stk_max > nv->stk_min)
                snprintf(hint, sizeof(hint), "请输入 %d-%d 位口令", nv->stk_min, nv->stk_max);
            else if (nv->stk_min > 0)
                snprintf(hint, sizeof(hint), "请输入 %d 位口令", nv->stk_min);
            else
                snprintf(hint, sizeof(hint), "请输入确认口令");
            gfx_text_vcenter(g, FONT_UI, 13, 160, 145, hint, th->txt_muted, 200, ALIGN_CENTER);
        } else if (nv->stk_hide) {
            char mask[64] = "";
            for (int i = 0; i < plen && i < 16; i++) strcat(mask, "• ");
            gfx_text_vcenter(g, FONT_UI, 18, 152, 145, mask, RGB(255, 255, 255), 255, ALIGN_CENTER);
        } else {
            gfx_text_vcenter(g, FONT_UI, 18, 152, 145, nv->stk_pin, RGB(255, 255, 255), 255, ALIGN_CENTER);
        }
        char cnt[16];
        snprintf(cnt, sizeof(cnt), "%d/%d", plen, nv->stk_max);
        gfx_text_vcenter(g, FONT_UI, 11, 290, 145, cnt, ok_ready ? RGB(52, 211, 153) : th->txt_muted, 220, ALIGN_RIGHT);

        /* 3x4 numeric keypad */
        static const char *KLAB[12] = { "1","2","3","4","5","6","7","8","9","清空","0","退格" };
        for (int idx = 0; idx < 12; idx++) {
            int col = idx % 3, row = idx / 3;
            int bx = 22 + col * 94, by = 174 + row * 55;
            gfx_round_rect(g, bx, by, 86, 47, 14, RGB(30, 41, 59), 225, th->txt_sub, 85);
            gfx_text_vcenter(g, FONT_UI, (idx == 9 || idx == 11) ? 13 : 20,
                             bx + 43, by + 23, KLAB[idx], th->txt_main, 255, ALIGN_CENTER);
            if (idx == 9)       gfx_hit_add(g, bx, by, 86, 47, ACT_STK_CLR, 0);
            else if (idx == 11) gfx_hit_add(g, bx, by, 86, 47, ACT_STK_DEL, 0);
            else {
                int dig = (idx == 10) ? 0 : (idx + 1);
                gfx_hit_add(g, bx, by, 86, 47, ACT_STK_DIGIT, dig);
            }
        }

        /* Cancel / Confirm buttons */
        gfx_round_rect(g, 22, 404, 132, 46, 14, RGB(51, 65, 85), 235, th->txt_sub, 90);
        gfx_text_vcenter(g, FONT_UI, 15, 88, 427, "取消", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 22, 404, 132, 46, ACT_STK_CANCEL, 0);

        gfx_round_rect(g, 166, 404, 132, 46, 14, ok_ready ? th->accent : RGB(51, 65, 85),
                       ok_ready ? 240 : 180, ok_ready ? th->accent : th->txt_sub, ok_ready ? 255 : 90);
        gfx_text_vcenter(g, FONT_UI, 15, 232, 427, "确定",
                         ok_ready ? RGB(255, 255, 255) : th->txt_muted, 255, ALIGN_CENTER);
        gfx_hit_add(g, 166, 404, 132, 46, ACT_STK_OK, 0);
    } else if (nv->stk_cmd == 0x24 && nv->stk_item_cnt > 0) {
        /* SELECT_ITEM with pagination (6 items per page, supports up to 16 items) */
        gfx_text_vcenter(g, FONT_UI, 14, 22, 62, nv->stk_text[0] ? nv->stk_text : "请选择操作", th->txt_main, 255, ALIGN_LEFT);
        int per_page = 6;
        int total_pages = (nv->stk_item_cnt + per_page - 1) / per_page;
        if (total_pages < 1) total_pages = 1;
        int page = nv->stk_page;
        if (page < 0) page = 0;
        if (page >= total_pages) page = total_pages - 1;
        int start = page * per_page;
        int end = start + per_page;
        if (end > nv->stk_item_cnt) end = nv->stk_item_cnt;
        for (int i = start; i < end; i++) {
            int row = i - start;
            int by = 86 + row * 50;
            gfx_round_rect(g, 20, by, 280, 42, 12, RGB(30, 41, 59), 225, th->txt_sub, 85);
            char item_line[80];
            snprintf(item_line, sizeof(item_line), "%d. %s", i + 1, nv->stk_item_labels[i]);
            gfx_text_vcenter(g, FONT_UI, 14, 34, by + 21, item_line, th->txt_main, 255, ALIGN_LEFT);
            gfx_hit_add(g, 20, by, 280, 42, ACT_STK_ITEM, nv->stk_item_ids[i]);
        }
        if (total_pages > 1) {
            int has_prev = (page > 0);
            int has_next = (page + 1 < total_pages);
            gfx_round_rect(g, 20, 404, 84, 46, 14,
                           has_prev ? RGB(30, 41, 59) : RGB(15, 23, 42),
                           has_prev ? 235 : 140, th->txt_sub, has_prev ? 95 : 40);
            gfx_text_vcenter(g, FONT_UI, 13, 62, 427, "上一页",
                             has_prev ? th->txt_main : th->txt_muted, 255, ALIGN_CENTER);
            if (has_prev) gfx_hit_add(g, 20, 404, 84, 46, ACT_STK_PAGE, -1);

            char clbl[24];
            snprintf(clbl, sizeof(clbl), "取消 %d/%d", page + 1, total_pages);
            gfx_round_rect(g, 112, 404, 96, 46, 14, RGB(51, 65, 85), 235, th->txt_sub, 90);
            gfx_text_vcenter(g, FONT_UI, 13, 160, 427, clbl, th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, 112, 404, 96, 46, ACT_STK_CANCEL, 0);

            gfx_round_rect(g, 216, 404, 84, 46, 14,
                           has_next ? th->accent : RGB(15, 23, 42),
                           has_next ? 230 : 140, has_next ? th->accent : th->txt_sub, has_next ? 255 : 40);
            gfx_text_vcenter(g, FONT_UI, 13, 258, 427, "下一页",
                             has_next ? RGB(255, 255, 255) : th->txt_muted, 255, ALIGN_CENTER);
            if (has_next) gfx_hit_add(g, 216, 404, 84, 46, ACT_STK_PAGE, 1);
        } else {
            gfx_round_rect(g, 22, 404, 276, 46, 14, RGB(51, 65, 85), 235, th->txt_sub, 90);
            gfx_text_vcenter(g, FONT_UI, 15, 160, 427, "取消", th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, 22, 404, 276, 46, ACT_STK_CANCEL, 0);
        }
    } else {
        /* Mode 1 (消息认证) or Mode 2 (一键认证): DISPLAY_TEXT / GET_INKEY */
        int text_y = 74;
        int max_lines = 10;
        if (code_buf[0]) {
            gfx_round_rect(g, 22, 62, 276, 56, 14, RGB(12, 28, 56), 240, RGB(255, 204, 0), 225);
            gfx_text_vcenter(g, FONT_UI, 34, 160, 90, code_buf, RGB(255, 214, 10), 255, ALIGN_CENTER);
            text_y = 136;
            max_lines = 9;
        }
        int nl = utf8_wrap_lines(nv->stk_text, FONT_UI, 14, 276, wlines, max_lines);
        for (int i = 0; i < nl; i++)
            gfx_text_vcenter(g, FONT_UI, 14, 22, text_y + i * 24, wlines[i], th->txt_main, 250, ALIGN_LEFT);

        gfx_round_rect(g, 22, 404, 132, 46, 14, RGB(51, 65, 85), 235, th->txt_sub, 90);
        gfx_text_vcenter(g, FONT_UI, 15, 88, 427, "取消", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 22, 404, 132, 46, ACT_STK_CANCEL, 0);

        gfx_round_rect(g, 166, 404, 132, 46, 14, th->accent, 240, th->accent, 255);
        gfx_text_vcenter(g, FONT_UI, 15, 232, 427, "确定", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 166, 404, 132, 46, ACT_STK_OK, 0);
    }
}

static int draw_sub_stk(gfx_ctx_t *g, const u60_state_t *s, const gfx_theme_t *th)
{
    int y = 70;
    int online = (g_stk_fd >= 0);

    /* Status Card */
    gfx_glass_card(g, 10, y, 300, 56, 14, online);
    gfx_round_rect(g, 20, y + 12, 32, 32, 8,
                   online ? RGB(14, 165, 233) : RGB(100, 116, 139), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 12, 36, y + 28, "STK", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 62, y + 20,
                     online ? "SIM 卡应用服务已就绪" : "SIM 卡应用服务未连接",
                     th->txt_main, 255, ALIGN_LEFT);
    {
        char sub[64];
        if (!strcmp(s->sim_state, "absent") || !s->iccid[0])
            snprintf(sub, sizeof(sub), "未检测到 SIM 卡");
        else
            snprintf(sub, sizeof(sub), "点击下方菜单直接唤起 SIM 卡 STK 应用");
        gfx_text_vcenter(g, FONT_UI, 11, 62, y + 39, sub,
                         online ? RGB(125, 211, 252) : th->txt_muted, 235, ALIGN_LEFT);
    }
    y += 66;

    /* Load dynamically cached SETUP_MENU items from /tmp/u60-stk-menu.json if available */
    int ids[12];
    char labels[12][64];
    int cnt = 0;
    int has_129 = 0, has_1 = 0;
    FILE *fp = fopen("/tmp/u60-stk-menu.json", "r");
    if (fp) {
        char buf[2048];
        size_t nr = fread(buf, 1, sizeof(buf) - 1, fp);
        fclose(fp);
        buf[nr] = '\\0';
        const char *it = strstr(buf, "\\"items\\":[");
        if (it) {
            const char *q = it + 9;
            while (*q && *q != ']' && cnt < 12) {
                const char *obj = strchr(q, '{');
                if (!obj) break;
                const char *end = strchr(obj, '}');
                if (!end) break;
                char seg[160];
                size_t slen = (size_t)(end - obj + 1);
                if (slen >= sizeof(seg)) slen = sizeof(seg) - 1;
                memcpy(seg, obj, slen);
                seg[slen] = '\\0';
                int id = (int)json_get_int(seg, "id", 0);
                char lbl[64] = "";
                if (id > 0 && json_get(seg, "label", lbl, sizeof(lbl))) {
                    ids[cnt] = id;
                    snprintf(labels[cnt], 64, "%s", lbl);
                    if (id == 129) has_129 = 1;
                    if (id == 1)   has_1 = 1;
                    cnt++;
                }
                q = end + 1;
            }
        }
    }

    /* Render dynamic items from SIM SETUP_MENU */
    for (int i = 0; i < cnt; i++) {
        gfx_glass_card(g, 10, y, 300, 58, 14, i == 0);
        gfx_text_vcenter(g, FONT_UI, 15, 24, y + 21, labels[i], th->txt_main, 255, ALIGN_LEFT);
        char msub[48];
        snprintf(msub, sizeof(msub), "SIM 卡菜单 #%d · 点击打开", ids[i]);
        gfx_text_vcenter(g, FONT_UI, 11, 24, y + 41, msub, th->txt_sub, 235, ALIGN_LEFT);
        gfx_chevron_right(g, 292.0f, (float)(y + 29), 4.0f, th->txt_sub, 230);
        gfx_hit_add(g, 10, y, 300, 58, ACT_STK_MENU_SEL, ids[i]);
        y += 66;
    }

    /* Quick-launch entries if SIM boot-time SETUP_MENU wasn't cached */
    if (!has_129) {
        gfx_glass_card(g, 10, y, 300, 62, 14, 1);
        gfx_round_rect(g, 20, y + 14, 34, 34, 10, RGB(16, 185, 129), 225, RGB(255, 255, 255), 40);
        gfx_text_vcenter(g, FONT_UI, 13, 37, y + 31, "SIM", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_text_vcenter(g, FONT_UI, 15, 64, y + 22, "SIM 快捷确认", th->txt_main, 255, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 11, 64, y + 43, "中国移动超级 SIM · 菜单 #129", RGB(110, 231, 183), 240, ALIGN_LEFT);
        gfx_chevron_right(g, 292.0f, (float)(y + 31), 4.2f, th->txt_sub, 235);
        gfx_hit_add(g, 10, y, 300, 62, ACT_STK_MENU_SEL, 129);
        y += 70;
    }
    if (!has_1) {
        gfx_glass_card(g, 10, y, 300, 56, 14, 0);
        gfx_text_vcenter(g, FONT_UI, 14, 24, y + 20, "通用 SIM 卡主菜单", th->txt_main, 255, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 11, 24, y + 39, "联通 / 电信 / 其他运营商 · 菜单 #1", th->txt_muted, 230, ALIGN_LEFT);
        gfx_chevron_right(g, 292.0f, (float)(y + 28), 4.0f, th->txt_sub, 220);
        gfx_hit_add(g, 10, y, 300, 56, ACT_STK_MENU_SEL, 1);
        y += 64;
    }

    /* Info Hint Card */
    gfx_glass_card(g, 10, y, 300, 82, 14, 0);
    gfx_text_vcenter(g, FONT_UI, 12, 22, y + 20, "支持常用功能（打开后自动分页展示）：", th->txt_sub, 245, ALIGN_LEFT);
    gfx_text_vcenter(g, FONT_UI, 11, 22, y + 42, "• PIN认证模式设置 · 密码修改 · 提示音设置", th->txt_muted, 235, ALIGN_LEFT);
    gfx_text_vcenter(g, FONT_UI, 11, 22, y + 62, "• 卡信息上报 · 卡应用状态 · 版本信息 · 恢复网络", th->txt_muted, 235, ALIGN_LEFT);
    y += 92;
    return y;
}

static int draw_sub_dialer(gfx_ctx_t *g, const u60_state_t *s, const ui_nav_t *nv, const gfx_theme_t *th)
{
    char hs_name[64] = "";
    int hs_ok = usb_headset_connected(hs_name, sizeof(hs_name));
    int y = 66;

    /* Headset & IMS status strip */
    gfx_round_rect(g, 14, y, 292, 26, 13,
                   hs_ok ? RGB(16, 185, 129) : RGB(51, 65, 85), hs_ok ? 55 : 160,
                   hs_ok ? RGB(16, 185, 129) : th->txt_sub, hs_ok ? 180 : 80);
    char sbuf[96];
    if (hs_ok)
        snprintf(sbuf, sizeof(sbuf), "USB 耳麦已连接%s", s->voice_ims ? " · VoNR/VoLTE 就绪" : "");
    else
        snprintf(sbuf, sizeof(sbuf), "未检测到 Type-C 耳麦%s", s->voice_ims ? " · VoNR 就绪" : "");
    gfx_text_vcenter(g, FONT_UI, 11, 160, y + 13, sbuf,
                     hs_ok ? RGB(110, 231, 183) : th->txt_sub, 255, ALIGN_CENTER);
    y += 34;

    /* Number display box */
    gfx_round_rect(g, 14, y, 292, 46, 14, RGB(15, 23, 42), 235, th->accent, nv->dial_num[0] ? 190 : 75);
    if (nv->dial_num[0]) {
        char nfit[32];
        utf8_fit_px(nfit, sizeof(nfit), nv->dial_num, FONT_NUM, 24, 268);
        gfx_text_vcenter(g, FONT_NUM, 24, 160, y + 23, nfit, RGB(255, 255, 255), 255, ALIGN_CENTER);
    } else {
        gfx_text_vcenter(g, FONT_UI, 14, 160, y + 23, "请输入电话号码", th->txt_muted, 200, ALIGN_CENTER);
    }
    y += 56;

    /* 3x4 phone keypad: 1-9, *, 0, # */
    static const char *DLAB[12] = { "1","2","3","4","5","6","7","8","9","*","0","#" };
    for (int idx = 0; idx < 12; idx++) {
        int col = idx % 3, row = idx / 3;
        int bx = 18 + col * 96, by = y + row * 56;
        gfx_round_rect(g, bx, by, 88, 48, 14, RGB(30, 41, 59), 225, th->txt_sub, 85);
        gfx_text_vcenter(g, FONT_NUM, 22, bx + 44, by + 24, DLAB[idx], th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, bx, by, 88, 48, ACT_DIAL_CHAR, (int)(unsigned char)DLAB[idx][0]);
    }
    y += 4 * 56 + 6;

    /* Bottom row: 清空 | 拨号 (green) | 退格 */
    gfx_round_rect(g, 18, y, 76, 46, 16, RGB(51, 65, 85), 230, th->txt_sub, 85);
    gfx_text_vcenter(g, FONT_UI, 14, 56, y + 23, "清空", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 18, y, 76, 46, ACT_DIAL_CLR, 0);

    int can_call = (nv->dial_num[0] != '\\0');
    gfx_round_rect(g, 104, y, 112, 46, 23,
                   can_call ? RGB(16, 185, 129) : RGB(51, 65, 85),
                   can_call ? 245 : 180, RGB(255, 255, 255), can_call ? 50 : 25);
    gfx_text_vcenter(g, FONT_UI, 16, 160, y + 23, "拨号",
                     can_call ? RGB(255, 255, 255) : th->txt_muted, 255, ALIGN_CENTER);
    gfx_hit_add(g, 104, y, 112, 46, ACT_DIAL_CALL, 0);

    gfx_round_rect(g, 226, y, 76, 46, 16, RGB(51, 65, 85), 230, th->txt_sub, 85);
    gfx_text_vcenter(g, FONT_UI, 14, 264, y + 23, "退格", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 226, y, 76, 46, ACT_DIAL_DEL, 0);

    return y + 54;
}

""" + draw_anchor, 1)

# 5. Render modals in render_frame (SMS popup below call/STK, STK modal at top priority)
render_anchor = "    if (nv->pwr_sheet) draw_power_sheet(g, nv, now_ms, th);\n    if (is_voice_call_active(s)) draw_call_modal(g, s, now_ms, th);"
assert render_anchor in s, "missing render_frame modal anchor"
s = s.replace(render_anchor, """    if (nv->sms_popup_open && ms_before(now_ms, nv->sms_popup_until))
        draw_sms_popup_modal(g, s, nv, now_ms, th);
    if (nv->pwr_sheet) draw_power_sheet(g, nv, now_ms, th);
    if (is_voice_call_active(s)) {
        draw_call_modal(g, s, now_ms, th);
    } else {
        g_call_dtmf_open = 0;
        g_call_dtmf_buf[0] = '\\0';
    }
    if (nv->stk_open) draw_stk_modal(g, nv, now_ms, th);""", 1)

# 6. Handle touch actions in handle_action()
act_case_anchor = "    case ACT_CLOSE_MODAL:"
assert act_case_anchor in s, "missing ACT_CLOSE_MODAL anchor"
s = s.replace(act_case_anchor, """    case ACT_SMS_POPUP_CLOSE:
        nv->sms_popup_open = 0;
        break;
    case ACT_SMS_POPUP_OPEN:
        nv->sms_popup_open = 0;
        nv->in_cover = 0;
        nv->in_shade = 0;
        nv->subpage = SUB_SMS;
        nv->scroll_y = 0;
        break;
    case ACT_SMS_POPUP_DEL:
        nv->sms_popup_open = 0;
        if (s->sms_n > 0 && s->sms[0].id[0]) {
            sms_delete_ids_async(s->sms[0].id);
            g_sms_refresh_at = now_ms + 1600;
            show_toast(nv, "正在删除该短信...", now_ms);
        } else {
            show_toast(nv, "未找到可删除的短信 ID", now_ms);
        }
        break;
    case ACT_SMS_BATCH_TOGGLE:
        g_sms_batch_mode = !g_sms_batch_mode;
        g_sms_sel_mask = 0;
        g_sms_delall_confirm_until = 0;
        break;
    case ACT_SMS_BATCH_ITEM:
        if (param >= 0 && param < 64) {
            g_sms_sel_mask ^= (1ULL << param);
        }
        break;
    case ACT_SMS_BATCH_SELALL: {
        int lim = s->sms_n > 64 ? 64 : s->sms_n;
        uint64_t full = (lim >= 64) ? ~0ULL : ((1ULL << lim) - 1ULL);
        g_sms_sel_mask = (g_sms_sel_mask == full) ? 0ULL : full;
        break;
    }
    case ACT_SMS_BATCH_DEL: {
        char ids[512] = "";
        int cnt = 0;
        int lim = s->sms_n > 64 ? 64 : s->sms_n;
        for (int i = 0; i < lim; i++) {
            if ((g_sms_sel_mask & (1ULL << i)) && s->sms[i].id[0]) {
                if (ids[0] && strlen(ids) + 1 < sizeof(ids)) strcat(ids, ",");
                if (strlen(ids) + strlen(s->sms[i].id) + 1 < sizeof(ids)) {
                    strcat(ids, s->sms[i].id);
                    cnt++;
                }
            }
        }
        if (cnt == 0) {
            show_toast(nv, "请先勾选要删除的短信", now_ms);
        } else {
            sms_delete_ids_async(ids);
            g_sms_sel_mask = 0;
            g_sms_batch_mode = 0;
            g_sms_refresh_at = now_ms + 1800;
            char tmsg[48];
            snprintf(tmsg, sizeof(tmsg), "正在删除 %d 条短信...", cnt);
            show_toast(nv, tmsg, now_ms);
        }
        break;
    }
    case ACT_SMS_BATCH_DELALL:
        if (s->sms_n == 0) {
            show_toast(nv, "收件箱已为空", now_ms);
        } else if (g_sms_delall_confirm_until && ms_before(now_ms, g_sms_delall_confirm_until)) {
            sms_delete_ids_async("all");
            g_sms_sel_mask = 0;
            g_sms_batch_mode = 0;
            g_sms_delall_confirm_until = 0;
            g_sms_refresh_at = now_ms + 2200;
            show_toast(nv, "正在清空全部短信...", now_ms);
        } else {
            g_sms_delall_confirm_until = now_ms + 3500;
            show_toast(nv, "请再点一次「清空全部」确认", now_ms);
        }
        break;
    case ACT_STK_DIGIT: {
        int plen = (int)strlen(nv->stk_pin);
        if (plen < nv->stk_max && plen < (int)sizeof(nv->stk_pin) - 1) {
            nv->stk_pin[plen] = (char)('0' + (param % 10));
            nv->stk_pin[plen + 1] = '\\0';
        }
        break;
    }
    case ACT_STK_DEL: {
        int plen = (int)strlen(nv->stk_pin);
        if (plen > 0) nv->stk_pin[plen - 1] = '\\0';
        break;
    }
    case ACT_STK_CLR:
        memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
        break;
    case ACT_STK_OK: {
        if (nv->stk_cmd == 0x23 && (int)strlen(nv->stk_pin) < nv->stk_min) {
            show_toast(nv, "口令位数不足", now_ms);
            break;
        }
        char reply[64];
        if (nv->stk_cmd == 0x23)
            snprintf(reply, sizeof(reply), "OK %s\\n", nv->stk_pin);
        else if (nv->stk_cmd == 0x22 && nv->stk_yesno)
            snprintf(reply, sizeof(reply), "OK 1\\n");
        else
            snprintf(reply, sizeof(reply), "OK\\n");
        stk_send_reply(reply);
        memset(reply, 0, sizeof(reply));
        memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
        nv->stk_open = 0;
        break;
    }
    case ACT_STK_ITEM: {
        char reply[32];
        snprintf(reply, sizeof(reply), "ITEM %d\\n", param);
        stk_send_reply(reply);
        nv->stk_open = 0;
        break;
    }
    case ACT_STK_PAGE: {
        int total_pages = (nv->stk_item_cnt + 5) / 6;
        if (total_pages < 1) total_pages = 1;
        nv->stk_page += param;
        if (nv->stk_page < 0) nv->stk_page = 0;
        if (nv->stk_page >= total_pages) nv->stk_page = total_pages - 1;
        break;
    }
    case ACT_STK_MENU_SEL: {
        stk_try_connect();
        if (g_stk_fd < 0) {
            show_toast(nv, "SIM 卡应用服务未就绪", now_ms);
        } else {
            char cmd[32];
            snprintf(cmd, sizeof(cmd), "MENU_SEL %d\\n", param);
            stk_send_reply(cmd);
            show_toast(nv, "正在唤起 SIM 卡菜单...", now_ms);
        }
        break;
    }
    case ACT_STK_CANCEL:
        stk_send_reply("CANCEL\\n");
        memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
        nv->stk_open = 0;
        break;
    case ACT_DIAL_CHAR: {
        int dlen = (int)strlen(nv->dial_num);
        if (dlen < (int)sizeof(nv->dial_num) - 1) {
            nv->dial_num[dlen] = (char)param;
            nv->dial_num[dlen + 1] = '\\0';
        }
        break;
    }
    case ACT_DIAL_DEL: {
        int dlen = (int)strlen(nv->dial_num);
        if (dlen > 0) nv->dial_num[dlen - 1] = '\\0';
        break;
    }
    case ACT_DIAL_CLR:
        nv->dial_num[0] = '\\0';
        break;
    case ACT_DIAL_CALL:
        if (!nv->dial_num[0]) {
            show_toast(nv, "请先输入号码", now_ms);
        } else if (!s->voice_enabled) {
            show_toast(nv, "请先开启语音通话开关", now_ms);
        } else {
            voice_dial_async(nv->dial_num);
            show_toast(nv, "正在拨号...", now_ms);
        }
        break;
    case ACT_VOICE_DTMF_TOGGLE:
        g_call_dtmf_open = !g_call_dtmf_open;
        break;
    case ACT_VOICE_DTMF_KEY: {
        char ch = (char)param;
        int blen = (int)strlen(g_call_dtmf_buf);
        if (blen >= 16) {
            memmove(g_call_dtmf_buf, g_call_dtmf_buf + 1, 16);
            blen = 15;
        }
        g_call_dtmf_buf[blen] = ch;
        g_call_dtmf_buf[blen + 1] = '\\0';
        voice_dtmf_async(ch);
        break;
    }
    case ACT_CLOSE_MODAL:""", 1)

# 6b. Add Dialpad shortcut card at top of SUB_VOICE_LOG
vlog_anchor = "    /* Section 1: Voicemail Recordings */"
assert vlog_anchor in s, "missing SUB_VOICE_LOG Section 1 anchor"
s = s.replace(vlog_anchor, """    /* Quick Dialpad Launch Card + USB Headset Status */
    {
        char hs_name[48] = "";
        int hs_ok = usb_headset_connected(hs_name, sizeof(hs_name));
        gfx_glass_card(g, 10, y, 300, 56, 14, hs_ok);
        gfx_round_rect(g, 20, y + 12, 32, 32, 10, RGB(16, 185, 129), 235, RGB(255, 255, 255), 40);
        gfx_icon_phone(g, 36, y + 28, RGB(255, 255, 255));
        gfx_text_vcenter(g, FONT_UI, 14, 60, y + 20, "打开拨号盘", th->txt_main, 255, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 11, 60, y + 38,
                         hs_ok ? "Type-C 耳麦已就绪 · 点击拨打电话" : "点击输入号码发起 VoNR/VoLTE 通话",
                         hs_ok ? RGB(110, 231, 183) : th->txt_sub, 240, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 14, 294, y + 28, "›", th->txt_muted, 220, ALIGN_RIGHT);
        gfx_hit_add(g, 10, y, 300, 56, ACT_OPEN_SUB, SUB_DIALER);
        y += 66;
    }

    /* Section 1: Voicemail Recordings */""", 1)

# 6c. Wire SUB_DIALER title & draw dispatch + SUB_SMS Batch Delete header & list UI
sms_hdr_anchor = '''    case SUB_SMS:
        title = "短信收件箱";
        if (count_unread_sms(s, nv) > 0) {
            rtag = "全部已读";
            ract = ACT_SMS_READ_ALL;
        }
        break;'''
assert sms_hdr_anchor in s, "missing SUB_SMS header anchor"
s = s.replace(sms_hdr_anchor, '''    case SUB_SMS:
        title = g_sms_batch_mode ? "批量删除短信" : "短信收件箱";
        if (s->sms_n > 0) {
            rtag = g_sms_batch_mode ? "完成" : "批量删除";
            ract = ACT_SMS_BATCH_TOGGLE;
        }
        break;''', 1)

sms_list_anchor = '''    for (int i = 0; i < count; i++) {
        const u60_sms_t *m = &list[i];
        int unread = !is_sms_read(nv, m);
        int card_h = 68;

        gfx_glass_card(g, 10, y, 300, card_h, 14, unread);
        gfx_hit_add(g, 10, y, 300, card_h, ACT_SMS_OPEN, i);

        int lx = 22;
        if (unread) {
            gfx_disc(g, 20.0f, (float)(y + 21), 4.0f, RGB(10, 132, 255), 255);
            lx = 31;
        }'''
assert sms_list_anchor in s, "missing draw_sub_sms list anchor"
s = s.replace(sms_list_anchor, '''    if (g_sms_batch_mode) {
        int sel_cnt = 0;
        int lim = count > 64 ? 64 : count;
        for (int k = 0; k < lim; k++)
            if (g_sms_sel_mask & (1ULL << k)) sel_cnt++;

        /* Batch Action Bar: 全选 | 删除所选(N) | 清空全部 */
        gfx_round_rect(g, 10, y, 76, 36, 12, RGB(51, 65, 85), 235, th->txt_sub, 95);
        gfx_text_vcenter(g, FONT_UI, 12, 48, y + 18, (sel_cnt == lim && lim > 0) ? "取消全选" : "全选",
                         th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 10, y, 76, 36, ACT_SMS_BATCH_SELALL, 0);

        char del_lbl[28];
        snprintf(del_lbl, sizeof(del_lbl), "删除(%d)", sel_cnt);
        gfx_round_rect(g, 94, y, 114, 36, 12,
                       sel_cnt > 0 ? RGB(220, 38, 38) : RGB(51, 65, 85),
                       sel_cnt > 0 ? 240 : 175, RGB(255, 255, 255), sel_cnt > 0 ? 45 : 25);
        gfx_text_vcenter(g, FONT_UI, 13, 151, y + 18, del_lbl,
                         sel_cnt > 0 ? RGB(255, 255, 255) : th->txt_muted, 255, ALIGN_CENTER);
        gfx_hit_add(g, 94, y, 114, 36, ACT_SMS_BATCH_DEL, 0);

        gfx_round_rect(g, 216, y, 94, 36, 12, RGB(127, 29, 29), 220, RGB(248, 113, 113), 130);
        gfx_text_vcenter(g, FONT_UI, 12, 263, y + 18, "清空全部", RGB(254, 202, 202), 255, ALIGN_CENTER);
        gfx_hit_add(g, 216, y, 94, 36, ACT_SMS_BATCH_DELALL, 0);
        y += 44;
    }

    for (int i = 0; i < count; i++) {
        const u60_sms_t *m = &list[i];
        int unread = !is_sms_read(nv, m);
        int checked = (g_sms_batch_mode && i < 64 && (g_sms_sel_mask & (1ULL << i)));
        int card_h = 68;

        gfx_glass_card(g, 10, y, 300, card_h, 14, g_sms_batch_mode ? checked : unread);
        gfx_hit_add(g, 10, y, 300, card_h, g_sms_batch_mode ? ACT_SMS_BATCH_ITEM : ACT_SMS_OPEN, i);

        int lx = 22;
        if (g_sms_batch_mode) {
            gfx_round_rect(g, 18, y + 23, 22, 22, 11,
                           checked ? RGB(220, 38, 38) : RGB(15, 23, 42), 235,
                           checked ? RGB(248, 113, 113) : th->txt_sub, 180);
            if (checked)
                gfx_text_vcenter(g, FONT_UI, 13, 29, y + 34, "✓", RGB(255, 255, 255), 255, ALIGN_CENTER);
            lx = 48;
        } else if (unread) {
            gfx_disc(g, 20.0f, (float)(y + 21), 4.0f, RGB(10, 132, 255), 255);
            lx = 31;
        }''', 1)

title_anchor = '    case SUB_BARK:      title = "消息推送"; break;'
assert title_anchor in s, "missing SUB_BARK title anchor"
s = s.replace(title_anchor, '    case SUB_BARK:      title = "消息推送"; break;\n    case SUB_STK:       title = "SIM 卡应用 (STK)"; break;\n    case SUB_DIALER:    title = "拨号盘"; break;', 1)

disp_anchor = "    case SUB_VOICE_LOG:  end_y = draw_sub_voice_log(g, s, nv, th); break;"
assert disp_anchor in s, "missing SUB_VOICE_LOG dispatch anchor"
s = s.replace(disp_anchor, "    case SUB_VOICE_LOG:  end_y = draw_sub_voice_log(g, s, nv, th); break;\n    case SUB_STK:        end_y = draw_sub_stk(g, s, th); break;\n    case SUB_DIALER:     end_y = draw_sub_dialer(g, s, nv, th); break;", 1)

# 6c2. Add Card 5: SIM 卡应用 (STK) right below 语音通话与留言 in draw_sub_tools()
tools_end_anchor = """    gfx_hit_add(g, 10, 374, 236, 86, ACT_OPEN_SUB, SUB_VOICE_LOG);
    gfx_hit_add(g, 246, 374, 64, 86, ACT_VOICE_TOGGLE, 0);
    return 468;"""
assert tools_end_anchor in s, "missing draw_sub_tools end anchor"
s = s.replace(tools_end_anchor, """    gfx_hit_add(g, 10, 374, 236, 86, ACT_OPEN_SUB, SUB_VOICE_LOG);
    gfx_hit_add(g, 246, 374, 64, 86, ACT_VOICE_TOGGLE, 0);

    /* Card 5: SIM Toolkit (STK) Application Menu (y=470, h=74) */
    gfx_glass_card(g, 10, 470, 300, 74, 16, g_stk_fd >= 0);
    gfx_round_rect(g, 22, 491, 32, 32, 8, RGB(14, 165, 233), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 11, 38, 507, "STK", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 64, 498, "SIM 卡应用 (STK)", th->txt_main, 255, ALIGN_LEFT);
    gfx_text_vcenter(g, FONT_UI, 12, 64, 520, "SIM 快捷确认 · 菜单查询与设置 ›", th->txt_sub, 240, ALIGN_LEFT);
    gfx_chevron_right(g, 293.0f, 507.0f, 3.6f, th->txt_muted, 210);
    gfx_hit_add(g, 10, 470, 300, 74, ACT_OPEN_SUB, SUB_STK);
    return 552;""", 1)

# 6d. Enhance draw_call_modal: add In-Call DTMF keypad + green Answer button + USB headset status
call_start_anchor = "    gfx_glass_card(g, 16, 74, 288, 330, 24, 1);"
assert call_start_anchor in s, "missing draw_call_modal card anchor"
s = s.replace(call_start_anchor, '''    if (g_call_dtmf_open && !incoming && !vm_act) {
        /* Full-screen In-Call DTMF Dialpad */
        gfx_glass_card(g, 8, 14, 304, 452, 20, 1);

        char hdr[48];
        int d = s->voice_duration >= 0 ? s->voice_duration : 0;
        snprintf(hdr, sizeof(hdr), "%s  %02d:%02d",
                 s->voice_number[0] ? s->voice_number : "通话中", d / 60, d % 60);
        gfx_text_vcenter(g, FONT_UI, 13, 20, 36, hdr, RGB(110, 231, 183), 255, ALIGN_LEFT);

        gfx_round_rect(g, 244, 22, 58, 28, 14, RGB(51, 65, 85), 230, th->txt_sub, 100);
        gfx_text_vcenter(g, FONT_UI, 12, 273, 36, "收起", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 238, 18, 68, 36, ACT_VOICE_DTMF_TOGGLE, 0);

        /* Pressed DTMF digits display */
        gfx_round_rect(g, 18, 58, 284, 40, 12, RGB(15, 23, 42), 235, th->accent, g_call_dtmf_buf[0] ? 185 : 70);
        if (g_call_dtmf_buf[0]) {
            gfx_text_vcenter(g, FONT_NUM, 22, 160, 78, g_call_dtmf_buf, RGB(255, 214, 10), 255, ALIGN_CENTER);
        } else {
            gfx_text_vcenter(g, FONT_UI, 12, 160, 78, "点击数字键发送 DTMF 菜单按键", th->txt_muted, 210, ALIGN_CENTER);
        }

        /* 3x4 DTMF Keypad */
        static const char *KLAB[12] = { "1","2","3","4","5","6","7","8","9","*","0","#" };
        for (int idx = 0; idx < 12; idx++) {
            int col = idx % 3, row = idx / 3;
            int bx = 18 + col * 96, by = 110 + row * 68;
            gfx_round_rect(g, bx, by, 88, 56, 14, RGB(30, 41, 59), 230, th->txt_sub, 95);
            gfx_text_vcenter(g, FONT_NUM, 24, bx + 44, by + 28, KLAB[idx], RGB(255, 255, 255), 255, ALIGN_CENTER);
            gfx_hit_add(g, bx, by, 88, 56, ACT_VOICE_DTMF_KEY, (int)(unsigned char)KLAB[idx][0]);
        }

        /* Bottom controls: 静音 + 挂断 */
        gfx_round_rect(g, 18, 400, 136, 48, 24,
                       s->voice_muted ? RGB(245, 158, 11) : RGB(51, 65, 85),
                       235, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 14, 86, 424,
                         s->voice_muted ? "取消静音" : "静音", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 14, 396, 144, 56, ACT_VOICE_MUTE, 0);

        gfx_round_rect(g, 166, 400, 136, 48, 24, RGB(220, 38, 38), 240, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 234, 424, "挂断", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 162, 396, 144, 56, ACT_VOICE_HANGUP, 0);
        return;
    }

    gfx_glass_card(g, 16, 74, 288, 338, 24, 1);''', 1)

call_hint_anchor = '''    if (incoming) {
        gfx_round_rect(g, 32, 330, 120, 46, 23, RGB(220, 38, 38), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 92, 353, "挂断", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 28, 326, 128, 54, ACT_VOICE_HANGUP, 0);

        gfx_round_rect(g, 168, 330, 120, 46, 23, RGB(139, 92, 246), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 228, 353, "转留言", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 164, 326, 128, 54, ACT_VOICE_DIVERT_VM, 0);
    } else if (vm_act) {
        gfx_round_rect(g, 66, 330, 188, 46, 23, RGB(220, 38, 38), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 160, 353, "结束留言", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 60, 326, 200, 54, ACT_VOICE_HANGUP, 0);
    } else {
        gfx_round_rect(g, 32, 330, 120, 46, 23,
                       s->voice_muted ? RGB(245, 158, 11) : RGB(255, 255, 255),
                       s->voice_muted ? 230 : 32, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 14, 92, 353,
                         s->voice_muted ? "取消静音" : "静音",
                         RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 28, 326, 128, 54, ACT_VOICE_MUTE, 0);

        gfx_round_rect(g, 168, 330, 120, 46, 23, RGB(220, 38, 38), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 228, 353, "挂断", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 164, 326, 128, 54, ACT_VOICE_HANGUP, 0);
    }'''
assert call_hint_anchor in s, "missing draw_call_modal buttons anchor"
s = s.replace(call_hint_anchor, '''    {
        char hs_name[48] = "";
        if (usb_headset_connected(hs_name, sizeof(hs_name))) {
            gfx_text_vcenter(g, FONT_UI, 11, 160, 304, "USB Type-C 耳麦已连接 · 本机音频通道", RGB(110, 231, 183), 245, ALIGN_CENTER);
        }
    }
    if (incoming) {
        gfx_round_rect(g, 26, 322, 128, 44, 22, RGB(220, 38, 38), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 90, 344, "挂断", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 22, 318, 136, 52, ACT_VOICE_HANGUP, 0);

        gfx_round_rect(g, 166, 322, 128, 44, 22, RGB(16, 185, 129), 245, RGB(255, 255, 255), 50);
        gfx_text_vcenter(g, FONT_UI, 15, 230, 344, "接听", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 162, 318, 136, 52, ACT_VOICE_ANSWER, 0);

        gfx_round_rect(g, 92, 374, 136, 28, 14, RGB(139, 92, 246), 195, RGB(255, 255, 255), 40);
        gfx_text_vcenter(g, FONT_UI, 12, 160, 388, "转语音留言", RGB(255, 255, 255), 245, ALIGN_CENTER);
        gfx_hit_add(g, 88, 372, 144, 32, ACT_VOICE_DIVERT_VM, 0);
    } else if (vm_act) {
        gfx_round_rect(g, 66, 330, 188, 46, 23, RGB(220, 38, 38), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 160, 353, "结束留言", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 60, 326, 200, 54, ACT_VOICE_HANGUP, 0);
    } else {
        gfx_round_rect(g, 26, 322, 128, 44, 22,
                       s->voice_muted ? RGB(245, 158, 11) : RGB(255, 255, 255),
                       s->voice_muted ? 230 : 32, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 14, 90, 344,
                         s->voice_muted ? "取消静音" : "静音",
                         RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 22, 318, 136, 52, ACT_VOICE_MUTE, 0);

        gfx_round_rect(g, 166, 322, 128, 44, 22, RGB(220, 38, 38), 238, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 15, 230, 344, "挂断", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 162, 318, 136, 52, ACT_VOICE_HANGUP, 0);

        gfx_round_rect(g, 82, 374, 156, 28, 14, RGB(14, 165, 233), 215, RGB(255, 255, 255), 45);
        gfx_text_vcenter(g, FONT_UI, 12, 160, 388, "拨号盘 (DTMF)", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 76, 372, 168, 34, ACT_VOICE_DTMF_TOGGLE, 0);
    }''', 1)

# 7. Trigger SMS popup on new SMS wake (both screen-off and screen-on)
sms_wake_anchor = """                if (wake_sms) {
                    st.sms_pend_until = ms_deadline(now, 1800);
                    state_request_sms_refresh();
                }"""
assert sms_wake_anchor in s, "missing wake_sms anchor"
s = s.replace(sms_wake_anchor, """                if (wake_sms) {
                    st.sms_pend_until = ms_deadline(now, 1800);
                    state_request_sms_refresh();
                    if (!wake_call && !nv.stk_open) {
                        nv.sms_popup_open = 1;
                        nv.sms_popup_until = ms_deadline(now, 22000);
                    }
                }""", 1)

# 7b. Clear stale SMS popup when entering sleep so manual wake never shows old SMS
sleep_anchor = "    nv->pwr_sheet = 0;\n    nv->qr_modal = 0;"
assert sleep_anchor in s, "missing enter_sleep_screen anchor"
s = s.replace(sleep_anchor, "    nv->pwr_sheet = 0;\n    nv->qr_modal = 0;\n    nv->sms_popup_open = 0;", 1)

# 8. Poll STK Unix socket in main loop + wake screen on incoming STK prompt + auto-expire SMS popup
poll_anchor = "        struct pollfd pfds[6];\n        int nfds = 0, idx_t = -1, idx_wp = -1, idx_wms = -1, idx_uev = -1, idx_pmg = -1;"
assert poll_anchor in s, "missing pollfd anchor"
s = s.replace(poll_anchor, """        stk_try_connect();
        int stk_ev = stk_poll_read(&nv, now);
        if (stk_ev == 2) {
            if (!screen_on) {
                wake_screen_now(&g, &disp, &nv, &st, &screen_on, &last_input_ms, now, 0, 0);
            } else {
                last_input_ms = now;
            }
            dirty = 1;
        } else if (stk_ev == 1) {
            dirty = 1;
        }
        if (nv.sms_popup_open && !ms_before(now, nv.sms_popup_until)) {
            nv.sms_popup_open = 0;
            dirty = 1;
        }
        if (nv.subpage != SUB_SMS && g_sms_batch_mode) {
            g_sms_batch_mode = 0;
            g_sms_sel_mask = 0;
        }
        if (g_sms_refresh_at && !ms_before(now, g_sms_refresh_at)) {
            g_sms_refresh_at = 0;
            state_request_sms_refresh();
            dirty = 1;
        }

        struct pollfd pfds[7];
        int nfds = 0, idx_t = -1, idx_wp = -1, idx_wms = -1, idx_uev = -1, idx_pmg = -1, idx_stk = -1;
        if (g_stk_fd >= 0) { idx_stk = nfds; pfds[nfds].fd = g_stk_fd; pfds[nfds].events = POLLIN; nfds++; }""", 1)

after_poll_anchor = "        if (pr > 0 && idx_wp >= 0 && (pfds[idx_wp].revents & POLLIN)) {"
assert after_poll_anchor in s, "missing after_poll anchor"
s = s.replace(after_poll_anchor, """        if (pr > 0 && idx_stk >= 0 && (pfds[idx_stk].revents & (POLLIN | POLLHUP | POLLERR))) {
            int se = stk_poll_read(&nv, now);
            if (se == 2) {
                if (!screen_on)
                    wake_screen_now(&g, &disp, &nv, &st, &screen_on, &last_input_ms, now, 0, 0);
                else
                    last_input_ms = now;
                dirty = 1;
            } else if (se == 1) {
                dirty = 1;
            }
        }
        if (pr > 0 && idx_wp >= 0 && (pfds[idx_wp].revents & POLLIN)) {""", 1)

p.write_text(s, "utf-8")
print("Successfully patched", p)
