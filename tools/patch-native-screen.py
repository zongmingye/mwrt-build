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

# 1b. Add SUB_NFC, SUB_CLASH, SUB_WEATHER, SUB_STK & SUB_DIALER enum values
m_sub = re.search(r"(SUB_LATENCY\s*=\s*22,[\s\S]*?)(\n\};)", s)
assert m_sub, "missing SUB_LATENCY enum block"
s = s[:m_sub.start(2)] + "\n    SUB_NFC        = 95,\n    SUB_CLASH      = 96,\n    SUB_WEATHER    = 97,\n    SUB_STK        = 98,\n    SUB_DIALER     = 99," + s[m_sub.start(2):]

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
    ACT_VOICE_DTMF_KEY,
    ACT_WEATHER_REFRESH,
    ACT_WEATHER_CITY_TOGGLE,
    ACT_WEATHER_PROV_SEL,
    ACT_WEATHER_CITY_SET,
    ACT_CLASH_REFRESH,
    ACT_CLASH_TOGGLE,
    ACT_CLASH_MODE,
    ACT_CLASH_GROUP,
    ACT_CLASH_NODE,
    ACT_NFC_MODE,""" + s[m_act.start(2):]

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
static int draw_sub_weather(gfx_ctx_t *g, const gfx_theme_t *th);
static int draw_sub_clash(gfx_ctx_t *g, const gfx_theme_t *th);
static int draw_sub_nfc(gfx_ctx_t *g, const gfx_theme_t *th);

typedef struct {
    int  ok;
    char active[16];
    char title[48];
    char summary[64];
    char uid[32];
    int  ndef_bytes;
    char vcard_name[48];
    char url_title[48];
    char shortcut_name[48];
} nfc_state_t;

static nfc_state_t g_nfc;
static time_t      g_nfc_loaded_at = 0;

static void nfc_ctl_async(const char *arg1, const char *arg2)
{
    pid_t pid = fork();
    if (pid == 0) {
        if (arg2)
            execl("/usr/sbin/u60-nfc-ctl", "u60-nfc-ctl", arg1, arg2, (char *)NULL);
        else
            execl("/usr/sbin/u60-nfc-ctl", "u60-nfc-ctl", arg1, (char *)NULL);
        _exit(127);
    }
}

static void nfc_load_state(int force)
{
    time_t now = time(NULL);
    if (!force && g_nfc_loaded_at && (now - g_nfc_loaded_at) < 2) return;
    g_nfc_loaded_at = now;
    memset(&g_nfc, 0, sizeof(g_nfc));
    snprintf(g_nfc.active, sizeof(g_nfc.active), "wifi");
    snprintf(g_nfc.title, sizeof(g_nfc.title), "一碰连 Wi-Fi");
    FILE *fp = fopen("/tmp/u60-nfc.state", "r");
    if (!fp) return;
    char line[256];
    while (fgets(line, sizeof(line), fp)) {
        size_t l = strlen(line);
        while (l > 0 && (line[l - 1] == '\\n' || line[l - 1] == '\\r')) line[--l] = '\\0';
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\\0';
        const char *k = line, *v = eq + 1;
        if (!strcmp(k, "ok"))                 g_nfc.ok = atoi(v);
        else if (!strcmp(k, "active"))        snprintf(g_nfc.active, sizeof(g_nfc.active), "%s", v);
        else if (!strcmp(k, "title"))         snprintf(g_nfc.title, sizeof(g_nfc.title), "%s", v);
        else if (!strcmp(k, "summary"))       snprintf(g_nfc.summary, sizeof(g_nfc.summary), "%s", v);
        else if (!strcmp(k, "uid"))           snprintf(g_nfc.uid, sizeof(g_nfc.uid), "%s", v);
        else if (!strcmp(k, "ndef_bytes"))    g_nfc.ndef_bytes = atoi(v);
        else if (!strcmp(k, "vcard_name"))    snprintf(g_nfc.vcard_name, sizeof(g_nfc.vcard_name), "%s", v);
        else if (!strcmp(k, "url_title"))     snprintf(g_nfc.url_title, sizeof(g_nfc.url_title), "%s", v);
        else if (!strcmp(k, "shortcut_name")) snprintf(g_nfc.shortcut_name, sizeof(g_nfc.shortcut_name), "%s", v);
    }
    fclose(fp);
}

/* -------------------- Weather & OpenClash State Caches -------------------- */
typedef struct {
    char date[16];
    char wd[16];
    char desc[24];
    char tmin[12];
    char tmax[12];
    char hum[12];
} wx_day_t;

typedef struct {
    int  ok;
    int  is_manual;
    char city[48];
    char updated[16];
    char temp[12];
    char feels[12];
    char hum[12];
    char wind[12];
    char desc[24];
    char err[64];
    int  day_cnt;
    wx_day_t days[5];
} wx_state_t;

static wx_state_t g_wx;
static time_t     g_wx_loaded_at = 0;
static int        g_wx_pick_city = 0;
static int        g_wx_pick_prov = -1;

typedef struct {
    const char *prov;
    int         cnt;
    const char *cities[12];
} wx_prov_t;

static const wx_prov_t WX_PROVS[34] = {
    { "北京",   1, { "北京" } },
    { "上海",   1, { "上海" } },
    { "天津",   1, { "天津" } },
    { "重庆",   1, { "重庆" } },
    { "江西",  11, { "南昌","九江","赣州","上饶","宜春","吉安","抚州","景德镇","萍乡","新余","鹰潭" } },
    { "广东",  12, { "广州","深圳","东莞","佛山","珠海","惠州","中山","汕头","江门","湛江","肇庆","茂名" } },
    { "浙江",  11, { "杭州","宁波","温州","嘉兴","湖州","绍兴","金华","台州","舟山","衢州","丽水" } },
    { "江苏",  12, { "南京","苏州","无锡","常州","南通","扬州","徐州","盐城","泰州","镇江","淮安","连云港" } },
    { "福建",   9, { "福州","厦门","泉州","漳州","莆田","宁德","三明","南平","龙岩" } },
    { "四川",  10, { "成都","绵阳","德阳","宜宾","南充","泸州","乐山","眉山","达州","自贡" } },
    { "湖北",  10, { "武汉","宜昌","襄阳","荆州","黄石","十堰","孝感","荆门","咸宁","黄冈" } },
    { "湖南",  10, { "长沙","株洲","湘潭","衡阳","岳阳","常德","郴州","邵阳","益阳","张家界" } },
    { "安徽",  10, { "合肥","芜湖","蚌埠","安庆","马鞍山","阜阳","滁州","六安","宣城","黄山" } },
    { "山东",  10, { "济南","青岛","烟台","潍坊","临沂","济宁","淄博","威海","泰安","德州" } },
    { "河南",  10, { "郑州","洛阳","开封","南阳","新乡","安阳","许昌","商丘","信阳","周口" } },
    { "河北",  10, { "石家庄","唐山","保定","廊坊","邯郸","沧州","秦皇岛","张家口","承德","邢台" } },
    { "陕西",   8, { "西安","咸阳","宝鸡","渭南","汉中","延安","榆林","安康" } },
    { "山西",   8, { "太原","大同","晋中","运城","长治","临汾","吕梁","忻州" } },
    { "辽宁",   8, { "沈阳","大连","鞍山","抚顺","锦州","营口","丹东","盘锦" } },
    { "吉林",   6, { "长春","吉林","延吉","四平","通化","白山" } },
    { "黑龙江", 6, { "哈尔滨","齐齐哈尔","大庆","牡丹江","佳木斯","绥化" } },
    { "云南",   8, { "昆明","大理","丽江","曲靖","玉溪","红河","保山","西双版纳" } },
    { "贵州",   6, { "贵阳","遵义","六盘水","安顺","毕节","铜仁" } },
    { "广西",   8, { "南宁","桂林","柳州","北海","玉林","百色","梧州","钦州" } },
    { "海南",   4, { "海口","三亚","儋州","琼海" } },
    { "甘肃",   6, { "兰州","天水","酒泉","张掖","武威","庆阳" } },
    { "青海",   4, { "西宁","海东","格尔木","德令哈" } },
    { "内蒙古", 6, { "呼和浩特","包头","鄂尔多斯","赤峰","通辽","呼伦贝尔" } },
    { "新疆",   6, { "乌鲁木齐","喀什","伊宁","克拉玛依","库尔勒","吐鲁番" } },
    { "西藏",   4, { "拉萨","日喀则","林芝","昌都" } },
    { "宁夏",   4, { "银川","石嘴山","吴忠","中卫" } },
    { "香港",   1, { "香港" } },
    { "澳门",   1, { "澳门" } },
    { "台湾",   4, { "台北","高雄","台中","台南" } }
};

static void wx_ctl_async(const char *arg1, const char *arg2)
{
    pid_t pid = fork();
    if (pid == 0) {
        if (arg2)
            execl("/usr/sbin/u60-weather-ctl", "u60-weather-ctl", arg1, arg2, (char *)NULL);
        else
            execl("/usr/sbin/u60-weather-ctl", "u60-weather-ctl", arg1, (char *)NULL);
        _exit(127);
    }
}

static void wx_load_state(int force)
{
    time_t now = time(NULL);
    if (!force && g_wx_loaded_at && (now - g_wx_loaded_at) < 2) return;
    g_wx_loaded_at = now;
    memset(&g_wx, 0, sizeof(g_wx));
    FILE *fp = fopen("/tmp/u60-weather.state", "r");
    if (!fp) return;
    char line[256];
    while (fgets(line, sizeof(line), fp)) {
        size_t l = strlen(line);
        while (l > 0 && (line[l - 1] == '\\n' || line[l - 1] == '\\r')) line[--l] = '\\0';
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\\0';
        const char *k = line, *v = eq + 1;
        if (!strcmp(k, "ok"))           g_wx.ok = atoi(v);
        else if (!strcmp(k, "mode"))    g_wx.is_manual = !strcmp(v, "manual");
        else if (!strcmp(k, "city"))    snprintf(g_wx.city, sizeof(g_wx.city), "%s", v);
        else if (!strcmp(k, "updated")) snprintf(g_wx.updated, sizeof(g_wx.updated), "%s", v);
        else if (!strcmp(k, "temp"))    snprintf(g_wx.temp, sizeof(g_wx.temp), "%s", v);
        else if (!strcmp(k, "feels"))   snprintf(g_wx.feels, sizeof(g_wx.feels), "%s", v);
        else if (!strcmp(k, "hum"))     snprintf(g_wx.hum, sizeof(g_wx.hum), "%s", v);
        else if (!strcmp(k, "wind"))    snprintf(g_wx.wind, sizeof(g_wx.wind), "%s", v);
        else if (!strcmp(k, "desc"))    snprintf(g_wx.desc, sizeof(g_wx.desc), "%s", v);
        else if (!strcmp(k, "err"))     snprintf(g_wx.err, sizeof(g_wx.err), "%s", v);
        else if (k[0] == 'd' && k[1] >= '0' && k[1] <= '4' && k[2] == '\\0') {
            int idx = k[1] - '0';
            char copy[200];
            snprintf(copy, sizeof(copy), "%s", v);
            char *p = copy;
            char *f[6] = {0};
            for (int fi = 0; fi < 6 && p; fi++) {
                f[fi] = p;
                char *bar = strchr(p, '|');
                if (bar) { *bar = '\\0'; p = bar + 1; } else { p = NULL; }
            }
            if (f[0]) snprintf(g_wx.days[idx].date, sizeof(g_wx.days[idx].date), "%s", f[0]);
            if (f[1]) snprintf(g_wx.days[idx].wd,   sizeof(g_wx.days[idx].wd),   "%s", f[1]);
            if (f[2]) snprintf(g_wx.days[idx].desc, sizeof(g_wx.days[idx].desc), "%s", f[2]);
            if (f[3]) snprintf(g_wx.days[idx].tmin, sizeof(g_wx.days[idx].tmin), "%s", f[3]);
            if (f[4]) snprintf(g_wx.days[idx].tmax, sizeof(g_wx.days[idx].tmax), "%s", f[4]);
            if (f[5]) snprintf(g_wx.days[idx].hum,  sizeof(g_wx.days[idx].hum),  "%s", f[5]);
            if (idx + 1 > g_wx.day_cnt) g_wx.day_cnt = idx + 1;
        }
    }
    fclose(fp);
}

typedef struct {
    int  selectable;
    char name[48];
    char now[64];
    int  delay;
    int  node_cnt;
    char nodes[24][64];
} clash_grp_t;

typedef struct {
    int  running;
    char mode[16];
    char port[12];
    char updated[16];
    int  grp_cnt;
    clash_grp_t grps[8];
} clash_state_t;

static clash_state_t g_clash;
static time_t        g_clash_loaded_at = 0;
static int           g_clash_sel_grp = -1;

static void clash_ctl_async(const char *arg1, const char *arg2, const char *arg3)
{
    pid_t pid = fork();
    if (pid == 0) {
        if (arg3)
            execl("/usr/sbin/u60-clash-ctl", "u60-clash-ctl", arg1, arg2, arg3, (char *)NULL);
        else if (arg2)
            execl("/usr/sbin/u60-clash-ctl", "u60-clash-ctl", arg1, arg2, (char *)NULL);
        else
            execl("/usr/sbin/u60-clash-ctl", "u60-clash-ctl", arg1, (char *)NULL);
        _exit(127);
    }
}

static void clash_load_state(int force)
{
    time_t now = time(NULL);
    if (!force && g_clash_loaded_at && (now - g_clash_loaded_at) < 2) return;
    g_clash_loaded_at = now;
    memset(&g_clash, 0, sizeof(g_clash));
    FILE *fp = fopen("/tmp/u60-clash.state", "r");
    if (!fp) return;
    char line[2048];
    while (fgets(line, sizeof(line), fp)) {
        size_t l = strlen(line);
        while (l > 0 && (line[l - 1] == '\\n' || line[l - 1] == '\\r')) line[--l] = '\\0';
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\\0';
        const char *k = line, *v = eq + 1;
        if (!strcmp(k, "running"))      g_clash.running = atoi(v);
        else if (!strcmp(k, "mode"))    snprintf(g_clash.mode, sizeof(g_clash.mode), "%s", v);
        else if (!strcmp(k, "port"))    snprintf(g_clash.port, sizeof(g_clash.port), "%s", v);
        else if (!strcmp(k, "updated")) snprintf(g_clash.updated, sizeof(g_clash.updated), "%s", v);
        else if (k[0] == 'g' && k[1] >= '0' && k[1] <= '7' && k[2] == '\\0') {
            int idx = k[1] - '0';
            char copy[2048];
            snprintf(copy, sizeof(copy), "%s", v);
            char *p = copy;
            char *f[5] = {0};
            for (int fi = 0; fi < 5 && p; fi++) {
                f[fi] = p;
                char *bar = strchr(p, '|');
                if (bar) { *bar = '\\0'; p = bar + 1; } else { p = NULL; }
            }
            clash_grp_t *gr = &g_clash.grps[idx];
            gr->selectable = (f[0] && !strcmp(f[0], "sel"));
            if (f[1]) snprintf(gr->name, sizeof(gr->name), "%s", f[1]);
            if (f[2]) snprintf(gr->now,  sizeof(gr->now),  "%s", f[2]);
            if (f[3]) gr->delay = atoi(f[3]);
            gr->node_cnt = 0;
            if (f[4] && f[4][0]) {
                char *np = f[4];
                while (np && *np && gr->node_cnt < 24) {
                    char *tab = strchr(np, '\\t');
                    if (tab) *tab = '\\0';
                    snprintf(gr->nodes[gr->node_cnt], sizeof(gr->nodes[0]), "%s", np);
                    gr->node_cnt++;
                    np = tab ? (tab + 1) : NULL;
                }
            }
            if (idx + 1 > g_clash.grp_cnt) g_clash.grp_cnt = idx + 1;
        }
    }
    fclose(fp);
    if (g_clash_sel_grp >= g_clash.grp_cnt) g_clash_sel_grp = -1;
}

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

static int draw_sub_weather(gfx_ctx_t *g, const gfx_theme_t *th)
{
    wx_load_state(0);
    int y = 70;

    if (g_wx_pick_city) {
        if (g_wx_pick_prov >= 0 && g_wx_pick_prov < 34) {
            /* Step 2: City selection inside chosen province */
            const wx_prov_t *pr = &WX_PROVS[g_wx_pick_prov];
            gfx_glass_card(g, 10, y, 300, 42, 12, 0);
            gfx_text_vcenter(g, FONT_UI, 13, 22, y + 21, "‹ 返回选省份", RGB(125, 211, 252), 255, ALIGN_LEFT);
            gfx_text_vcenter(g, FONT_UI, 14, 298, y + 21, pr->prov, th->txt_main, 255, ALIGN_RIGHT);
            gfx_hit_add(g, 10, y, 300, 42, ACT_WEATHER_PROV_SEL, -1);
            y += 50;

            for (int i = 0; i < pr->cnt; i++) {
                int col = i % 2;
                int row = i / 2;
                int bx = 10 + col * 154;
                int by = y + row * 46;
                int sel = (g_wx.is_manual && strstr(g_wx.city, pr->cities[i]) != NULL);
                gfx_glass_card(g, bx, by, 146, 38, 12, sel);
                gfx_text_vcenter(g, FONT_UI, 14, bx + 73, by + 19, pr->cities[i],
                                 sel ? RGB(110, 231, 183) : th->txt_main, 255, ALIGN_CENTER);
                gfx_hit_add(g, bx, by, 146, 38, ACT_WEATHER_CITY_SET, (g_wx_pick_prov << 8) | i);
            }
            int rows = (pr->cnt + 1) / 2;
            y += rows * 46 + 10;
            return y;
        }

        /* Step 1: Auto-locate + 34 Chinese Provinces/Municipalities (3-column grid) */
        gfx_glass_card(g, 10, y, 300, 46, 14, !g_wx.is_manual);
        gfx_text_vcenter(g, FONT_UI, 13, 24, y + 23, "自动定位（出口查询归属城市）",
                         !g_wx.is_manual ? RGB(110, 231, 183) : th->txt_main, 255, ALIGN_LEFT);
        gfx_hit_add(g, 10, y, 300, 46, ACT_WEATHER_CITY_SET, -1);
        y += 54;

        for (int p = 0; p < 34; p++) {
            int col = p % 3;
            int row = p / 3;
            int bx = 10 + col * 102;
            int by = y + row * 42;
            int sel = (g_wx.is_manual && strstr(g_wx.city, WX_PROVS[p].prov) != NULL);
            gfx_glass_card(g, bx, by, 96, 35, 10, sel);
            gfx_text_vcenter(g, FONT_UI, 13, bx + 48, by + 17, WX_PROVS[p].prov,
                             sel ? RGB(110, 231, 183) : th->txt_main, 255, ALIGN_CENTER);
            if (WX_PROVS[p].cnt == 1)
                gfx_hit_add(g, bx, by, 96, 35, ACT_WEATHER_CITY_SET, (p << 8) | 0);
            else
                gfx_hit_add(g, bx, by, 96, 35, ACT_WEATHER_PROV_SEL, p);
        }
        y += ((34 + 2) / 3) * 42 + 8;

        gfx_round_rect(g, 10, y, 300, 40, 12, RGB(51, 65, 85), 230, th->txt_sub, 90);
        gfx_text_vcenter(g, FONT_UI, 14, 160, y + 20, "返回天气预报", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 10, y, 300, 40, ACT_WEATHER_CITY_TOGGLE, 0);
        y += 50;
        return y;
    }

    /* Current Weather Hero Card */
    gfx_glass_card(g, 10, y, 300, 124, 16, g_wx.ok);
    {
        char ctitle[64], cfit[64];
        snprintf(ctitle, sizeof(ctitle), "%s%s",
                 g_wx.city[0] ? g_wx.city : "正在获取天气...",
                 g_wx.is_manual ? " · 指定" : " · 自动");
        utf8_fit_px(cfit, sizeof(cfit), ctitle, FONT_UI, 13, 174);
        gfx_text_vcenter(g, FONT_UI, 13, 22, y + 22, cfit, th->txt_main, 255, ALIGN_LEFT);

        gfx_round_rect(g, 200, y + 10, 52, 24, 12, RGB(30, 41, 59), 230, th->txt_sub, 95);
        gfx_text_vcenter(g, FONT_UI, 11, 226, y + 22, "城市", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 198, y + 8, 56, 28, ACT_WEATHER_CITY_TOGGLE, 0);

        gfx_round_rect(g, 256, y + 10, 44, 24, 12, th->accent, 220, th->accent, 255);
        gfx_text_vcenter(g, FONT_UI, 11, 278, y + 22, "刷新", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 254, y + 8, 48, 28, ACT_WEATHER_REFRESH, 0);
    }

    if (g_wx.ok) {
        char tstr[20];
        snprintf(tstr, sizeof(tstr), "%s°C", g_wx.temp);
        gfx_text_vcenter(g, FONT_NUM, 34, 22, y + 72, tstr, RGB(255, 214, 10), 255, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 14, 22, y + 104, g_wx.desc, RGB(125, 211, 252), 255, ALIGN_LEFT);

        char r1[36], r2[36], r3[36];
        snprintf(r1, sizeof(r1), "湿度 %s%%", g_wx.hum);
        snprintf(r2, sizeof(r2), "体感 %s°C · 风 %skm/h", g_wx.feels, g_wx.wind);
        snprintf(r3, sizeof(r3), "更新于 %s", g_wx.updated);
        gfx_text_vcenter(g, FONT_UI, 14, 298, y + 58, r1, RGB(110, 231, 183), 255, ALIGN_RIGHT);
        gfx_text_vcenter(g, FONT_UI, 11, 298, y + 82, r2, th->txt_sub, 240, ALIGN_RIGHT);
        gfx_text_vcenter(g, FONT_UI, 11, 298, y + 104, r3, th->txt_muted, 220, ALIGN_RIGHT);
    } else {
        gfx_text_vcenter(g, FONT_UI, 13, 160, y + 74,
                         g_wx.err[0] ? g_wx.err : "点击右上角「刷新」获取近 5 天天气",
                         th->txt_muted, 235, ALIGN_CENTER);
    }
    y += 132;

    /* 5-Day Forecast Card */
    if (g_wx.ok && g_wx.day_cnt > 0) {
        int card_h = 34 + g_wx.day_cnt * 42;
        gfx_glass_card(g, 10, y, 300, card_h, 16, 0);
        gfx_text_vcenter(g, FONT_UI, 12, 22, y + 18, "近 5 天天气与温湿度预报", th->txt_sub, 240, ALIGN_LEFT);
        for (int i = 0; i < g_wx.day_cnt && i < 5; i++) {
            int ry = y + 32 + i * 42;
            if (i > 0)
                gfx_fill_rect(g, 20, ry, 280, 1, RGB(255, 255, 255), 22);
            char dcol[32], hcol[24], tcol[32];
            snprintf(dcol, sizeof(dcol), "%s %s", g_wx.days[i].wd, g_wx.days[i].date);
            snprintf(hcol, sizeof(hcol), "湿%s%%", g_wx.days[i].hum);
            snprintf(tcol, sizeof(tcol), "%s°~%s°C", g_wx.days[i].tmin, g_wx.days[i].tmax);
            gfx_text_vcenter(g, FONT_UI, 12, 22, ry + 21, dcol,
                             i == 0 ? RGB(255, 214, 10) : th->txt_main, 255, ALIGN_LEFT);
            gfx_text_vcenter(g, FONT_UI, 12, 116, ry + 21, g_wx.days[i].desc, RGB(125, 211, 252), 245, ALIGN_LEFT);
            gfx_text_vcenter(g, FONT_UI, 11, 212, ry + 21, hcol, RGB(110, 231, 183), 235, ALIGN_RIGHT);
            gfx_text_vcenter(g, FONT_UI, 13, 298, ry + 21, tcol, th->txt_main, 255, ALIGN_RIGHT);
        }
        y += card_h + 10;
    }
    return y;
}

static int draw_sub_clash(gfx_ctx_t *g, const gfx_theme_t *th)
{
    clash_load_state(0);
    int y = 70;

    /* Status & Control Header */
    gfx_glass_card(g, 10, y, 300, 56, 14, g_clash.running);
    gfx_round_rect(g, 20, y + 12, 32, 32, 8,
                   g_clash.running ? RGB(16, 185, 129) : RGB(100, 116, 139), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 12, 36, y + 28, "OC", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 60, y + 20,
                     g_clash.running ? "OpenClash 运行中" : "OpenClash 未运行",
                     th->txt_main, 255, ALIGN_LEFT);
    {
        char csub[48];
        snprintf(csub, sizeof(csub), "端口 %s · 更新 %s",
                 g_clash.port[0] ? g_clash.port : "9090",
                 g_clash.updated[0] ? g_clash.updated : "--:--");
        gfx_text_vcenter(g, FONT_UI, 11, 60, y + 39, csub, th->txt_muted, 230, ALIGN_LEFT);
    }
    gfx_round_rect(g, 198, y + 14, 48, 28, 12, RGB(30, 41, 59), 230, th->txt_sub, 95);
    gfx_text_vcenter(g, FONT_UI, 11, 222, y + 28, "刷新", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 196, y + 12, 52, 32, ACT_CLASH_REFRESH, 0);

    gfx_round_rect(g, 250, y + 14, 52, 28, 12,
                   g_clash.running ? RGB(220, 38, 38) : RGB(16, 185, 129), 235, RGB(255, 255, 255), 45);
    gfx_text_vcenter(g, FONT_UI, 11, 276, y + 28, g_clash.running ? "停止" : "启动",
                     RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 248, y + 12, 56, 32, ACT_CLASH_TOGGLE, 0);
    y += 64;

    /* 3-Way Mode Switcher: 直连 | 代理(规则) | 全局 */
    static const char *MLAB[3] = { "直连", "代理 (规则)", "全局" };
    static const char *MKEY[3] = { "direct", "rule", "global" };
    for (int i = 0; i < 3; i++) {
        int bx = 10 + i * 102;
        int act = (g_clash.mode[0] && !strcmp(g_clash.mode, MKEY[i]));
        gfx_round_rect(g, bx, y, 96, 40, 12,
                       act ? th->accent : RGB(30, 41, 59),
                       act ? 240 : 215, act ? th->accent : th->txt_sub, act ? 255 : 85);
        gfx_text_vcenter(g, FONT_UI, 13, bx + 48, y + 20, MLAB[i],
                         act ? RGB(255, 255, 255) : th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, bx, y, 96, 40, ACT_CLASH_MODE, i);
    }
    y += 48;

    if (!g_clash.running) {
        gfx_glass_card(g, 10, y, 300, 68, 14, 0);
        gfx_text_vcenter(g, FONT_UI, 13, 160, y + 26, "OpenClash 当前未运行", th->txt_sub, 240, ALIGN_CENTER);
        gfx_text_vcenter(g, FONT_UI, 11, 160, y + 48, "点击右上角「启动」或在 LuCI 配置订阅后刷新", th->txt_muted, 225, ALIGN_CENTER);
        return y + 78;
    }

    if (g_clash_sel_grp >= 0 && g_clash_sel_grp < g_clash.grp_cnt) {
        /* Node Selection View for Selected Group */
        const clash_grp_t *gr = &g_clash.grps[g_clash_sel_grp];
        gfx_glass_card(g, 10, y, 300, 42, 12, 0);
        gfx_text_vcenter(g, FONT_UI, 13, 22, y + 21, "‹ 返回策略组", RGB(125, 211, 252), 255, ALIGN_LEFT);
        {
            char gfit[48];
            utf8_fit_px(gfit, sizeof(gfit), gr->name, FONT_UI, 13, 175);
            gfx_text_vcenter(g, FONT_UI, 13, 298, y + 21, gfit, th->txt_main, 255, ALIGN_RIGHT);
        }
        gfx_hit_add(g, 10, y, 300, 42, ACT_CLASH_GROUP, -1);
        y += 50;

        for (int n = 0; n < gr->node_cnt; n++) {
            int is_cur = (gr->now[0] && strncmp(gr->nodes[n], gr->now, strlen(gr->now)) == 0);
            gfx_glass_card(g, 10, y, 300, 44, 12, is_cur);
            char nfit[64];
            utf8_fit_px(nfit, sizeof(nfit), gr->nodes[n], FONT_UI, 13, 252);
            gfx_text_vcenter(g, FONT_UI, 13, 22, y + 22, nfit,
                             is_cur ? RGB(110, 231, 183) : th->txt_main, 255, ALIGN_LEFT);
            if (is_cur)
                gfx_text_vcenter(g, FONT_UI, 14, 294, y + 22, "✓", RGB(110, 231, 183), 255, ALIGN_RIGHT);
            gfx_hit_add(g, 10, y, 300, 44, ACT_CLASH_NODE, n);
            y += 50;
        }
        return y + 8;
    }

    /* Strategy Group List View */
    if (g_clash.grp_cnt == 0) {
        gfx_glass_card(g, 10, y, 300, 56, 14, 0);
        gfx_text_vcenter(g, FONT_UI, 13, 160, y + 28, "暂无策略组信息，点击「刷新」重试", th->txt_muted, 235, ALIGN_CENTER);
        return y + 66;
    }

    for (int i = 0; i < g_clash.grp_cnt; i++) {
        const clash_grp_t *gr = &g_clash.grps[i];
        gfx_glass_card(g, 10, y, 300, 58, 14, i == 0);
        char gfit[48], nfit[64];
        utf8_fit_px(gfit, sizeof(gfit), gr->name, FONT_UI, 14, 196);
        gfx_text_vcenter(g, FONT_UI, 14, 22, y + 20, gfit, th->txt_main, 255, ALIGN_LEFT);
        if (gr->delay > 0) {
            char dstr[20];
            snprintf(dstr, sizeof(dstr), "%dms", gr->delay);
            gfx_text_vcenter(g, FONT_UI, 11, 282, y + 20, dstr,
                             gr->delay < 200 ? RGB(110, 231, 183) : RGB(251, 191, 36), 245, ALIGN_RIGHT);
        }
        utf8_fit_px(nfit, sizeof(nfit), gr->now[0] ? gr->now : "-", FONT_UI, 12, 248);
        gfx_text_vcenter(g, FONT_UI, 12, 22, y + 41, nfit, RGB(125, 211, 252), 240, ALIGN_LEFT);
        if (gr->selectable) {
            gfx_chevron_right(g, 293.0f, (float)(y + 29), 3.8f, th->txt_sub, 230);
            gfx_hit_add(g, 10, y, 300, 58, ACT_CLASH_GROUP, i);
        } else {
            gfx_text_vcenter(g, FONT_UI, 10, 296, y + 41, "自动", th->txt_muted, 215, ALIGN_RIGHT);
        }
        y += 64;
    }
    return y + 8;
}

static int draw_sub_nfc(gfx_ctx_t *g, const gfx_theme_t *th)
{
    nfc_load_state(0);
    int y = 70;
    int is_on = (strcmp(g_nfc.active, "off") != 0);

    /* Status Card */
    gfx_glass_card(g, 10, y, 300, 60, 14, is_on);
    gfx_round_rect(g, 20, y + 14, 34, 34, 9,
                   is_on ? RGB(139, 92, 246) : RGB(100, 116, 139), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 11, 37, y + 31, "NFC", RGB(255, 255, 255), 255, ALIGN_CENTER);
    {
        char tfit[48], sfit[64];
        utf8_fit_px(tfit, sizeof(tfit), g_nfc.title[0] ? g_nfc.title : "NFC 智能卡片", FONT_UI, 14, 224);
        gfx_text_vcenter(g, FONT_UI, 14, 62, y + 22, tfit, th->txt_main, 255, ALIGN_LEFT);
        if (g_nfc.summary[0])
            utf8_fit_px(sfit, sizeof(sfit), g_nfc.summary, FONT_UI, 11, 224);
        else
            snprintf(sfit, sizeof(sfit), "UID: %s", g_nfc.uid[0] ? g_nfc.uid : "FM11NT082C");
        gfx_text_vcenter(g, FONT_UI, 11, 62, y + 43, sfit,
                         is_on ? RGB(196, 181, 253) : th->txt_muted, 235, ALIGN_LEFT);
    }
    y += 68;

    static const char *NKEY[6] = { "wifi", "vcard", "url", "shortcut", "text", "off" };
    static const char *NLAB[6] = { "一碰连 Wi-Fi", "电子名片 (vCard)", "个人主页链接", "手机快捷指令", "自定义文本 / 码", "关闭 NFC 射频" };
    const char *NSUB[6] = {
        "手机贴近自动连接当前热点",
        g_nfc.vcard_name[0] ? g_nfc.vcard_name : "在 Web 页面配置名片信息",
        g_nfc.url_title[0] ? g_nfc.url_title : "在 Web 页面配置主页链接",
        g_nfc.shortcut_name[0] ? g_nfc.shortcut_name : "iOS 捷径 / Android Tasker",
        "自定义 UTF-8 文本或二维码",
        "清空 NDEF 并进入射频静默"
    };

    for (int i = 0; i < 6; i++) {
        int sel = (!strcmp(g_nfc.active, NKEY[i]));
        gfx_glass_card(g, 10, y, 300, 54, 14, sel);
        gfx_text_vcenter(g, FONT_UI, 14, 22, y + 19, NLAB[i],
                         sel ? RGB(110, 231, 183) : th->txt_main, 255, ALIGN_LEFT);
        char sfit[56];
        utf8_fit_px(sfit, sizeof(sfit), NSUB[i], FONT_UI, 11, 240);
        gfx_text_vcenter(g, FONT_UI, 11, 22, y + 38, sfit, th->txt_sub, 230, ALIGN_LEFT);
        if (sel)
            gfx_text_vcenter(g, FONT_UI, 15, 294, y + 27, "✓", RGB(110, 231, 183), 255, ALIGN_RIGHT);
        gfx_hit_add(g, 10, y, 300, 54, ACT_NFC_MODE, i);
        y += 60;
    }

    gfx_text_vcenter(g, FONT_UI, 11, 160, y + 10, "内容编辑与二维码请在 Web「网络 → NFC 智能卡片」配置", th->txt_muted, 215, ALIGN_CENTER);
    return y + 28;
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
    case ACT_WEATHER_REFRESH:
        wx_ctl_async("refresh", NULL);
        g_wx_loaded_at = 0;
        show_toast(nv, "正在刷新天气预报...", now_ms);
        break;
    case ACT_WEATHER_CITY_TOGGLE:
        g_wx_pick_city = !g_wx_pick_city;
        g_wx_pick_prov = -1;
        nv->scroll_y = 0;
        break;
    case ACT_WEATHER_PROV_SEL:
        g_wx_pick_prov = param;
        nv->scroll_y = 0;
        break;
    case ACT_WEATHER_CITY_SET:
        if (param < 0) {
            wx_ctl_async("set", "auto");
            g_wx_pick_city = 0;
            g_wx_pick_prov = -1;
            g_wx_loaded_at = 0;
            nv->scroll_y = 0;
            show_toast(nv, "已切回出口查询自动定位...", now_ms);
        } else {
            int p = (param >> 8) & 0xFF;
            int c = param & 0xFF;
            if (p >= 0 && p < 34 && c >= 0 && c < WX_PROVS[p].cnt) {
                char spec[64];
                snprintf(spec, sizeof(spec), "%s|%s", WX_PROVS[p].prov, WX_PROVS[p].cities[c]);
                wx_ctl_async("set", spec);
                g_wx_pick_city = 0;
                g_wx_pick_prov = -1;
                g_wx_loaded_at = 0;
                nv->scroll_y = 0;
                show_toast(nv, "正在切换城市并刷新天气...", now_ms);
            }
        }
        break;
    case ACT_CLASH_REFRESH:
        clash_ctl_async("status", NULL, NULL);
        g_clash_loaded_at = 0;
        show_toast(nv, "正在刷新 OpenClash 状态...", now_ms);
        break;
    case ACT_CLASH_TOGGLE:
        clash_ctl_async("toggle", NULL, NULL);
        g_clash_loaded_at = 0;
        show_toast(nv, g_clash.running ? "正在停止 OpenClash..." : "正在启动 OpenClash...", now_ms);
        break;
    case ACT_CLASH_MODE: {
        static const char *MKEY[3] = { "direct", "rule", "global" };
        static const char *MLBL[3] = { "已切换为直连模式", "已切换为规则代理", "已切换为全局代理" };
        if (param >= 0 && param < 3) {
            clash_ctl_async("mode", MKEY[param], NULL);
            g_clash_loaded_at = 0;
            show_toast(nv, MLBL[param], now_ms);
        }
        break;
    }
    case ACT_CLASH_GROUP:
        g_clash_sel_grp = param;
        nv->scroll_y = 0;
        break;
    case ACT_CLASH_NODE:
        if (g_clash_sel_grp >= 0 && g_clash_sel_grp < g_clash.grp_cnt &&
            param >= 0 && param < g_clash.grps[g_clash_sel_grp].node_cnt) {
            clash_ctl_async("select", g_clash.grps[g_clash_sel_grp].name,
                            g_clash.grps[g_clash_sel_grp].nodes[param]);
            g_clash_loaded_at = 0;
            show_toast(nv, "正在切换代理节点...", now_ms);
        }
        break;
    case ACT_NFC_MODE: {
        static const char *NKEY[6] = { "wifi", "vcard", "url", "shortcut", "text", "off" };
        static const char *NMSG[6] = { "已切换为一碰连 Wi-Fi", "已切换为电子名片", "已切换为个人主页链接", "已切换为快捷指令触发器", "已切换为自定义文本", "已关闭 NFC 射频" };
        if (param >= 0 && param < 6) {
            nfc_ctl_async("activate", NKEY[param]);
            g_nfc_loaded_at = 0;
            show_toast(nv, NMSG[param], now_ms);
        }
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
s = s.replace(title_anchor, '    case SUB_BARK:      title = "消息推送"; break;\n    case SUB_NFC:       title = "NFC 智能卡片"; break;\n    case SUB_CLASH:     title = "OpenClash 代理"; break;\n    case SUB_WEATHER:   title = "天气预报"; break;\n    case SUB_STK:       title = "SIM 卡应用 (STK)"; break;\n    case SUB_DIALER:    title = "拨号盘"; break;', 1)

disp_anchor = "    case SUB_VOICE_LOG:  end_y = draw_sub_voice_log(g, s, nv, th); break;"
assert disp_anchor in s, "missing SUB_VOICE_LOG dispatch anchor"
s = s.replace(disp_anchor, "    case SUB_VOICE_LOG:  end_y = draw_sub_voice_log(g, s, nv, th); break;\n    case SUB_NFC:        end_y = draw_sub_nfc(g, th); break;\n    case SUB_CLASH:      end_y = draw_sub_clash(g, th); break;\n    case SUB_WEATHER:    end_y = draw_sub_weather(g, th); break;\n    case SUB_STK:        end_y = draw_sub_stk(g, s, th); break;\n    case SUB_DIALER:     end_y = draw_sub_dialer(g, s, nv, th); break;", 1)

# 6c2. Add Cards 5/6/7 in draw_sub_tools(): SIM 卡应用 (STK), 天气预报, OpenClash 代理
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

    /* Card 6: Weather Forecast Card (y=552, h=74) */
    wx_load_state(0);
    gfx_glass_card(g, 10, 552, 300, 74, 16, g_wx.ok);
    gfx_round_rect(g, 22, 573, 32, 32, 8, RGB(245, 158, 11), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 12, 38, 589, g_wx.ok ? g_wx.temp : "°C", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 64, 580, "天气预报", th->txt_main, 255, ALIGN_LEFT);
    {
        char wsub[80], wfit[80];
        if (g_wx.ok)
            snprintf(wsub, sizeof(wsub), "%s · %s°C %s · 湿%s%%", g_wx.city, g_wx.temp, g_wx.desc, g_wx.hum);
        else
            snprintf(wsub, sizeof(wsub), "近 5 天天气与温湿度 · 支持指定城市");
        utf8_fit_px(wfit, sizeof(wfit), wsub, FONT_UI, 12, 220);
        gfx_text_vcenter(g, FONT_UI, 12, 64, 602, wfit, g_wx.ok ? RGB(253, 224, 71) : th->txt_sub, 240, ALIGN_LEFT);
    }
    gfx_chevron_right(g, 293.0f, 589.0f, 3.6f, th->txt_muted, 210);
    gfx_hit_add(g, 10, 552, 300, 74, ACT_OPEN_SUB, SUB_WEATHER);

    /* Card 7: OpenClash Proxy Control Card (y=634, h=74) */
    clash_load_state(0);
    gfx_glass_card(g, 10, 634, 300, 74, 16, g_clash.running);
    gfx_round_rect(g, 22, 655, 32, 32, 8,
                   g_clash.running ? RGB(16, 185, 129) : RGB(100, 116, 139), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 12, 38, 671, "OC", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 64, 662, "OpenClash 代理", th->txt_main, 255, ALIGN_LEFT);
    {
        char csub[80], cfit[80];
        if (g_clash.running) {
            const char *mtxt = !strcmp(g_clash.mode, "direct") ? "直连" :
                               (!strcmp(g_clash.mode, "global") ? "全局" : "规则");
            if (g_clash.grp_cnt > 0 && g_clash.grps[0].now[0])
                snprintf(csub, sizeof(csub), "%s · %s", mtxt, g_clash.grps[0].now);
            else
                snprintf(csub, sizeof(csub), "%s模式 · 点击切换节点", mtxt);
        } else {
            snprintf(csub, sizeof(csub), "未运行 · 点击管理模式与节点");
        }
        utf8_fit_px(cfit, sizeof(cfit), csub, FONT_UI, 12, 220);
        gfx_text_vcenter(g, FONT_UI, 12, 64, 684, cfit,
                         g_clash.running ? RGB(110, 231, 183) : th->txt_sub, 240, ALIGN_LEFT);
    }
    gfx_chevron_right(g, 293.0f, 671.0f, 3.6f, th->txt_muted, 210);
    gfx_hit_add(g, 10, 634, 300, 74, ACT_OPEN_SUB, SUB_CLASH);

    /* Card 8: Custom NDEF NFC Smart Card Switcher (y=716, h=74) */
    nfc_load_state(0);
    {
        int nfc_on = (strcmp(g_nfc.active, "off") != 0);
        gfx_glass_card(g, 10, 716, 300, 74, 16, nfc_on);
        gfx_round_rect(g, 22, 737, 32, 32, 8,
                       nfc_on ? RGB(139, 92, 246) : RGB(100, 116, 139), 225, RGB(255, 255, 255), 40);
        gfx_text_vcenter(g, FONT_UI, 10, 38, 753, "NFC", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_text_vcenter(g, FONT_UI, 14, 64, 744, "NFC 智能卡片", th->txt_main, 255, ALIGN_LEFT);
        char nsub[80], nfit[80];
        snprintf(nsub, sizeof(nsub), "%s · 点击一键切换 ›", g_nfc.title[0] ? g_nfc.title : "一碰连 Wi-Fi");
        utf8_fit_px(nfit, sizeof(nfit), nsub, FONT_UI, 12, 220);
        gfx_text_vcenter(g, FONT_UI, 12, 64, 766, nfit, nfc_on ? RGB(196, 181, 253) : th->txt_sub, 240, ALIGN_LEFT);
        gfx_chevron_right(g, 293.0f, 753.0f, 3.6f, th->txt_muted, 210);
        gfx_hit_add(g, 10, 716, 300, 74, ACT_OPEN_SUB, SUB_NFC);
    }
    return 798;""", 1)

# 6c3. Auto-refresh Clash/Weather/NFC when opening their subpages
open_sub_anchor = "        if (param == SUB_SMS || param == SUB_TOOLS) state_request_sms_refresh();"
assert open_sub_anchor in s, "missing ACT_OPEN_SUB anchor"
s = s.replace(open_sub_anchor, open_sub_anchor + """
        if (param == SUB_NFC) { nfc_ctl_async("status", NULL); }
        if (param == SUB_CLASH) { g_clash_sel_grp = -1; clash_ctl_async("status", NULL, NULL); }
        if (param == SUB_WEATHER) { g_wx_pick_city = 0; if (!g_wx.ok) wx_ctl_async("refresh", NULL); }""", 1)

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
