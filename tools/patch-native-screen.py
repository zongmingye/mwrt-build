#!/usr/bin/env python3
"""Patch native-screen/src/ui_main.c to add:
1. Top-priority SIM Quick Confirm (STK/QMI_CAT) modal with masked numeric PIN keypad
   connected via /tmp/u60-stk-cat.sock (wake-on-event, zero password persistence).
2. Incoming SMS popup modal (with highlighted verification code & wrapped Chinese body).
"""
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

# 2. Add new ACT_* enum values
act_anchor = "    ACT_CHPROBE_SELECT_CH,\n};"
assert act_anchor in s, "missing ACT enum anchor"
s = s.replace(act_anchor, """    ACT_CHPROBE_SELECT_CH,
    ACT_STK_DIGIT,
    ACT_STK_DEL,
    ACT_STK_CLR,
    ACT_STK_OK,
    ACT_STK_CANCEL,
    ACT_STK_ITEM,
    ACT_SMS_POPUP_CLOSE,
    ACT_SMS_POPUP_OPEN,
};""", 1)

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
    int      stk_item_cnt;
    int      stk_item_ids[8];
    char     stk_item_labels[8][64];
    /* Incoming SMS popup modal state */
    int      sms_popup_open;
    uint32_t sms_popup_until;
    char     sms_popup_seen_id[24];
} ui_nav_t;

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
    /* Parse optional items array for SELECT_ITEM (0x24) */
    nv->stk_item_cnt = 0;
    const char *it = strstr(line, "\\"items\\":[");
    if (it) {
        const char *q = it + 9;
        while (*q && *q != ']' && nv->stk_item_cnt < 8) {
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

    /* Bottom buttons: 关闭 / 查看全部 */
    gfx_round_rect(g, 24, 368, 128, 42, 14, RGB(30, 41, 59), 235, th->txt_sub, 90);
    gfx_text_vcenter(g, FONT_UI, 14, 88, 389, "关闭", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 24, 368, 128, 42, ACT_SMS_POPUP_CLOSE, 0);

    gfx_round_rect(g, 168, 368, 128, 42, 14, th->accent, 235, th->accent, 255);
    gfx_text_vcenter(g, FONT_UI, 14, 232, 389, "查看全部", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 168, 368, 128, 42, ACT_SMS_POPUP_OPEN, 0);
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
        /* SELECT_ITEM */
        gfx_text_vcenter(g, FONT_UI, 14, 22, 62, nv->stk_text[0] ? nv->stk_text : "请选择操作", th->txt_main, 255, ALIGN_LEFT);
        int show = nv->stk_item_cnt > 6 ? 6 : nv->stk_item_cnt;
        for (int i = 0; i < show; i++) {
            int by = 86 + i * 50;
            gfx_round_rect(g, 20, by, 280, 42, 12, RGB(30, 41, 59), 225, th->txt_sub, 85);
            gfx_text_vcenter(g, FONT_UI, 14, 34, by + 21, nv->stk_item_labels[i], th->txt_main, 255, ALIGN_LEFT);
            gfx_hit_add(g, 20, by, 280, 42, ACT_STK_ITEM, nv->stk_item_ids[i]);
        }
        gfx_round_rect(g, 22, 404, 276, 46, 14, RGB(51, 65, 85), 235, th->txt_sub, 90);
        gfx_text_vcenter(g, FONT_UI, 15, 160, 427, "取消", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 22, 404, 276, 46, ACT_STK_CANCEL, 0);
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

""" + draw_anchor, 1)

# 5. Render modals in render_frame (SMS popup below call/STK, STK modal at top priority)
render_anchor = "    if (nv->pwr_sheet) draw_power_sheet(g, nv, now_ms, th);\n    if (is_voice_call_active(s)) draw_call_modal(g, s, now_ms, th);"
assert render_anchor in s, "missing render_frame modal anchor"
s = s.replace(render_anchor, """    if (nv->sms_popup_open && ms_before(now_ms, nv->sms_popup_until))
        draw_sms_popup_modal(g, s, nv, now_ms, th);
    if (nv->pwr_sheet) draw_power_sheet(g, nv, now_ms, th);
    if (is_voice_call_active(s)) draw_call_modal(g, s, now_ms, th);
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
    case ACT_STK_CANCEL:
        stk_send_reply("CANCEL\\n");
        memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
        nv->stk_open = 0;
        break;
    case ACT_CLOSE_MODAL:""", 1)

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
