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

# 1b. Add SUB_WEATHER, SUB_STK & SUB_DIALER enum values
m_sub = re.search(r"(SUB_LATENCY\s*=\s*22,[\s\S]*?)(\n\};)", s)
assert m_sub, "missing SUB_LATENCY enum block"
s = s[:m_sub.start(2)] + "\n    SUB_USAGE      = 95,\n    SUB_CELLOPT    = 96,\n    SUB_WEATHER    = 97,\n    SUB_STK        = 98,\n    SUB_DIALER     = 99," + s[m_sub.start(2):]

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
    ACT_SMS_REPLY_OPEN,
    ACT_SMS_REPLY_CLOSE,
    ACT_SMS_REPLY_TAB,
    ACT_SMS_REPLY_PRESET,
    ACT_SMS_REPLY_CHAR,
    ACT_SMS_REPLY_BS,
    ACT_SMS_REPLY_CLR,
    ACT_SMS_REPLY_SEND,
    ACT_SMS_DETAIL_DEL,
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
    ACT_CELLOPT_RUN,
    ACT_CELLOPT_UNLOCK,
    ACT_CELLOPT_LOCK_IDX,
    ACT_CELLOPT_REFRESH,
    ACT_USAGE_QUERY,
    ACT_USAGE_REFRESH,""" + s[m_act.start(2):]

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

static int  g_sms_reply_open = 0;
static int  g_sms_reply_tab = 0; /* 0=常用短语, 1=数字键盘, 2=字母键盘 */
static int  g_sms_reply_sending = 0;
static char g_sms_reply_to[48] = "";
static char g_sms_reply_buf[160] = "";

typedef struct {
    const char *label;
    const char *value;
} sms_preset_t;

static const sms_preset_t SMS_REPLY_PRESETS[10] = {
    { "好的，收到",     "好的，收到" },
    { "稍后联系你",     "稍后联系你" },
    { "在忙，晚点回",   "正在忙，稍后回复您" },
    { "放门口/快递柜",  "请放门口或快递柜，谢谢" },
    { "1 (确认/选项1)", "1" },
    { "2 (选项2)",      "2" },
    { "Y (同意确认)",   "Y" },
    { "N (拒绝取消)",   "N" },
    { "TD (退订)",      "TD" },
    { "0000 (查业务)",  "0000" },
};

static void sms_utf8_pop_char(char *buf)
{
    if (!buf) return;
    size_t len = strlen(buf);
    if (len == 0) return;
    size_t i = len - 1;
    while (i > 0 && ((unsigned char)buf[i] & 0xC0) == 0x80) i--;
    buf[i] = '\\0';
}

static void sms_send_async(const char *dest, const char *text)
{
    if (!dest || !*dest || !text || !*text) return;
    char clean_dest[48];
    size_t j = 0;
    for (size_t i = 0; dest[i] && j + 1 < sizeof(clean_dest); i++) {
        char c = dest[i];
        if ((c >= '0' && c <= '9') || c == '+' || c == '*' || c == '#')
            clean_dest[j++] = c;
    }
    clean_dest[j] = '\\0';
    if (!clean_dest[0]) return;
    unlink("/tmp/u60-sms-send.res");
    unlink("/tmp/u60-sms-send.res.tmp");
    pid_t pid = fork();
    if (pid == 0) {
        execl("/bin/sh", "sh", "-c",
              "u60-ctl sms-send \\"$1\\" \\"$2\\" > /tmp/u60-sms-send.res.tmp 2>&1; mv -f /tmp/u60-sms-send.res.tmp /tmp/u60-sms-send.res",
              "sh", clean_dest, text, (char *)NULL);
        _exit(127);
    }
}

static void sms_delete_ids_async(const char *ids)
{
    if (!ids || !*ids) return;
    /* Sanitize: allow only [a-z0-9:,] or "all" */
    char clean[1024];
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
static int draw_sub_cellopt(gfx_ctx_t *g, const u60_state_t *s, const gfx_theme_t *th);
static int draw_sub_usage(gfx_ctx_t *g, const u60_state_t *s, const gfx_theme_t *th);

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
    char type[12];
    char label[48];
    char band[24];
    int  bw;
    char rsrp[12];
    char sinr[12];
    char dl[12];
    char ping[12];
    char score[12];
    char status[16];
    int  selected;
    int  pci;
    int  arfcn;
} cellopt_cand_t;

typedef struct {
    int  ok;
    int  optimizing;
    char mode[16];
    char city[48];
    char ext_node[36];
    char ext_dl[16];
    char ext_peak[16];
    char live_rat[16];
    char live_band[32];
    int  live_bw;
    int  live_pci;
    int  live_arfcn;
    char live_rsrp[12];
    char live_sinr[12];
    int  locked_pci;
    char rec_label[48];
    int  rec_pci;
    int  rec_arfcn;
    char rec_band[32];
    int  rec_bw;
    char rec_dl[16];
    char rec_ping[16];
    char rec_score[16];
    char reason[96];
    char updated[16];
    int  cand_cnt;
    cellopt_cand_t cands[6];
} cellopt_state_t;

static cellopt_state_t g_co;
static time_t          g_co_loaded_at = 0;

typedef struct {
    int  ok;
    int  querying;
    char carrier[32];
    char dest[16];
    char updated[16];
    char fee_bal[20];
    char fee_used[20];
    char voice_total[16];
    char voice_used[16];
    char voice_rem[16];
    int  voice_pct;
    char voice_src[16];
    char voice_note[96];
    int  local_voice_min;
    int  local_voice_calls;
    char gen_total[20];
    char gen_used[20];
    char gen_rem[20];
    int  gen_pct;
    int  dir_has;
    char dir_total[20];
    char dir_used[20];
    char dir_rem[20];
    int  dir_pct;
    char local_today[20];
    char local_month[20];
    char last_auto_date[16];
    int  queried_today;
    char err[96];
} usage_state_t;

static usage_state_t g_usg;
static time_t        g_usg_loaded_at = 0;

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

static void cellopt_ctl_async(const char *arg1, const char *arg2)
{
    if (!arg1 || !*arg1) return;
    pid_t pid = fork();
    if (pid == 0) {
        if (arg2 && *arg2)
            execl("/usr/sbin/u60-cell-opt", "u60-cell-opt", arg1, arg2, (char *)NULL);
        else
            execl("/usr/sbin/u60-cell-opt", "u60-cell-opt", arg1, (char *)NULL);
        _exit(1);
    }
}

static void cellopt_load_state(int force)
{
    time_t now = time(NULL);
    if (!force && g_co_loaded_at && (now - g_co_loaded_at) < 2) return;
    g_co_loaded_at = now;
    memset(&g_co, 0, sizeof(g_co));
    snprintf(g_co.mode, sizeof(g_co.mode), "auto");
    FILE *fp = fopen("/tmp/u60-cell-opt.ui", "r");
    if (!fp) return;
    char line[320];
    while (fgets(line, sizeof(line), fp)) {
        size_t l = strlen(line);
        while (l > 0 && (line[l - 1] == '\\n' || line[l - 1] == '\\r')) line[--l] = '\\0';
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\\0';
        const char *k = line;
        const char *v = eq + 1;
        if (!strcmp(k, "ok"))              g_co.ok = atoi(v);
        else if (!strcmp(k, "optimizing")) g_co.optimizing = atoi(v);
        else if (!strcmp(k, "mode"))       snprintf(g_co.mode, sizeof(g_co.mode), "%s", v);
        else if (!strcmp(k, "city"))       snprintf(g_co.city, sizeof(g_co.city), "%s", v);
        else if (!strcmp(k, "ext_node"))   snprintf(g_co.ext_node, sizeof(g_co.ext_node), "%s", v);
        else if (!strcmp(k, "ext_dl"))     snprintf(g_co.ext_dl, sizeof(g_co.ext_dl), "%s", v);
        else if (!strcmp(k, "ext_peak"))   snprintf(g_co.ext_peak, sizeof(g_co.ext_peak), "%s", v);
        else if (!strcmp(k, "live_rat"))   snprintf(g_co.live_rat, sizeof(g_co.live_rat), "%s", v);
        else if (!strcmp(k, "live_band"))  snprintf(g_co.live_band, sizeof(g_co.live_band), "%s", v);
        else if (!strcmp(k, "live_bw"))    g_co.live_bw = atoi(v);
        else if (!strcmp(k, "live_pci"))   g_co.live_pci = atoi(v);
        else if (!strcmp(k, "live_arfcn")) g_co.live_arfcn = atoi(v);
        else if (!strcmp(k, "live_rsrp"))  snprintf(g_co.live_rsrp, sizeof(g_co.live_rsrp), "%s", v);
        else if (!strcmp(k, "live_sinr"))  snprintf(g_co.live_sinr, sizeof(g_co.live_sinr), "%s", v);
        else if (!strcmp(k, "locked_pci")) g_co.locked_pci = atoi(v);
        else if (!strcmp(k, "rec_label"))  snprintf(g_co.rec_label, sizeof(g_co.rec_label), "%s", v);
        else if (!strcmp(k, "rec_pci"))    g_co.rec_pci = atoi(v);
        else if (!strcmp(k, "rec_arfcn"))  g_co.rec_arfcn = atoi(v);
        else if (!strcmp(k, "rec_band"))   snprintf(g_co.rec_band, sizeof(g_co.rec_band), "%s", v);
        else if (!strcmp(k, "rec_bw"))     g_co.rec_bw = atoi(v);
        else if (!strcmp(k, "rec_dl"))     snprintf(g_co.rec_dl, sizeof(g_co.rec_dl), "%s", v);
        else if (!strcmp(k, "rec_ping"))   snprintf(g_co.rec_ping, sizeof(g_co.rec_ping), "%s", v);
        else if (!strcmp(k, "rec_score"))  snprintf(g_co.rec_score, sizeof(g_co.rec_score), "%s", v);
        else if (!strcmp(k, "reason"))     snprintf(g_co.reason, sizeof(g_co.reason), "%s", v);
        else if (!strcmp(k, "updated"))    snprintf(g_co.updated, sizeof(g_co.updated), "%s", v);
        else if (k[0] == 'c' && k[1] >= '0' && k[1] <= '5' && k[2] == '\\0') {
            int idx = k[1] - '0';
            char copy[300];
            snprintf(copy, sizeof(copy), "%s", v);
            char *p = copy;
            char *f[13] = {0};
            for (int fi = 0; fi < 13 && p; fi++) {
                f[fi] = p;
                char *bar = strchr(p, '|');
                if (bar) { *bar = '\\0'; p = bar + 1; } else { p = NULL; }
            }
            if (f[0])  snprintf(g_co.cands[idx].type,   sizeof(g_co.cands[idx].type),   "%s", f[0]);
            if (f[1])  snprintf(g_co.cands[idx].label,  sizeof(g_co.cands[idx].label),  "%s", f[1]);
            if (f[2])  snprintf(g_co.cands[idx].band,   sizeof(g_co.cands[idx].band),   "%s", f[2]);
            if (f[3])  g_co.cands[idx].bw = atoi(f[3]);
            if (f[4])  snprintf(g_co.cands[idx].rsrp,   sizeof(g_co.cands[idx].rsrp),   "%s", f[4]);
            if (f[5])  snprintf(g_co.cands[idx].sinr,   sizeof(g_co.cands[idx].sinr),   "%s", f[5]);
            if (f[6])  snprintf(g_co.cands[idx].dl,     sizeof(g_co.cands[idx].dl),     "%s", f[6]);
            if (f[7])  snprintf(g_co.cands[idx].ping,   sizeof(g_co.cands[idx].ping),   "%s", f[7]);
            if (f[8])  snprintf(g_co.cands[idx].score,  sizeof(g_co.cands[idx].score),  "%s", f[8]);
            if (f[9])  snprintf(g_co.cands[idx].status, sizeof(g_co.cands[idx].status), "%s", f[9]);
            if (f[10]) g_co.cands[idx].selected = atoi(f[10]);
            if (f[11]) g_co.cands[idx].pci = atoi(f[11]);
            if (f[12]) g_co.cands[idx].arfcn = atoi(f[12]);
            if (idx + 1 > g_co.cand_cnt) g_co.cand_cnt = idx + 1;
        }
    }
    fclose(fp);
}

static void usage_ctl_async(const char *arg1)
{
    if (!arg1 || !*arg1) return;
    pid_t pid = fork();
    if (pid == 0) {
        execl("/usr/sbin/u60-usage-ctl", "u60-usage-ctl", arg1, (char *)NULL);
        _exit(1);
    }
}

static void usage_load_state(int force)
{
    time_t now = time(NULL);
    if (!force && g_usg_loaded_at && (now - g_usg_loaded_at) < 2) return;
    g_usg_loaded_at = now;
    memset(&g_usg, 0, sizeof(g_usg));
    g_usg.voice_pct = -1;
    g_usg.gen_pct = -1;
    g_usg.dir_pct = -1;
    FILE *fp = fopen("/tmp/u60-usage.ui", "r");
    if (!fp) return;
    char line[256];
    while (fgets(line, sizeof(line), fp)) {
        size_t l = strlen(line);
        while (l > 0 && (line[l - 1] == '\\n' || line[l - 1] == '\\r')) line[--l] = '\\0';
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\\0';
        const char *k = line;
        const char *v = eq + 1;
        if (!strcmp(k, "ok"))               g_usg.ok = atoi(v);
        else if (!strcmp(k, "querying"))    g_usg.querying = atoi(v);
        else if (!strcmp(k, "carrier"))     snprintf(g_usg.carrier, sizeof(g_usg.carrier), "%s", v);
        else if (!strcmp(k, "dest"))        snprintf(g_usg.dest, sizeof(g_usg.dest), "%s", v);
        else if (!strcmp(k, "updated"))     snprintf(g_usg.updated, sizeof(g_usg.updated), "%s", v);
        else if (!strcmp(k, "fee_bal"))     snprintf(g_usg.fee_bal, sizeof(g_usg.fee_bal), "%s", v);
        else if (!strcmp(k, "fee_used"))    snprintf(g_usg.fee_used, sizeof(g_usg.fee_used), "%s", v);
        else if (!strcmp(k, "voice_total"))       snprintf(g_usg.voice_total, sizeof(g_usg.voice_total), "%s", v);
        else if (!strcmp(k, "voice_used"))        snprintf(g_usg.voice_used, sizeof(g_usg.voice_used), "%s", v);
        else if (!strcmp(k, "voice_rem"))         snprintf(g_usg.voice_rem, sizeof(g_usg.voice_rem), "%s", v);
        else if (!strcmp(k, "voice_pct"))         g_usg.voice_pct = atoi(v);
        else if (!strcmp(k, "voice_src"))         snprintf(g_usg.voice_src, sizeof(g_usg.voice_src), "%s", v);
        else if (!strcmp(k, "voice_note"))        snprintf(g_usg.voice_note, sizeof(g_usg.voice_note), "%s", v);
        else if (!strcmp(k, "local_voice_min"))   g_usg.local_voice_min = atoi(v);
        else if (!strcmp(k, "local_voice_calls")) g_usg.local_voice_calls = atoi(v);
        else if (!strcmp(k, "gen_total"))         snprintf(g_usg.gen_total, sizeof(g_usg.gen_total), "%s", v);
        else if (!strcmp(k, "gen_used"))          snprintf(g_usg.gen_used, sizeof(g_usg.gen_used), "%s", v);
        else if (!strcmp(k, "gen_rem"))           snprintf(g_usg.gen_rem, sizeof(g_usg.gen_rem), "%s", v);
        else if (!strcmp(k, "gen_pct"))           g_usg.gen_pct = atoi(v);
        else if (!strcmp(k, "dir_has"))           g_usg.dir_has = atoi(v);
        else if (!strcmp(k, "dir_total"))         snprintf(g_usg.dir_total, sizeof(g_usg.dir_total), "%s", v);
        else if (!strcmp(k, "dir_used"))          snprintf(g_usg.dir_used, sizeof(g_usg.dir_used), "%s", v);
        else if (!strcmp(k, "dir_rem"))           snprintf(g_usg.dir_rem, sizeof(g_usg.dir_rem), "%s", v);
        else if (!strcmp(k, "dir_pct"))           g_usg.dir_pct = atoi(v);
        else if (!strcmp(k, "local_today"))       snprintf(g_usg.local_today, sizeof(g_usg.local_today), "%s", v);
        else if (!strcmp(k, "local_month"))       snprintf(g_usg.local_month, sizeof(g_usg.local_month), "%s", v);
        else if (!strcmp(k, "last_auto_date"))    snprintf(g_usg.last_auto_date, sizeof(g_usg.last_auto_date), "%s", v);
        else if (!strcmp(k, "queried_today"))     g_usg.queried_today = atoi(v);
        else if (!strcmp(k, "err"))               snprintf(g_usg.err, sizeof(g_usg.err), "%s", v);
    }
    fclose(fp);
}

static int usage_is_done_today(void)
{
    if (g_usg.queried_today) return 1;
    if (!g_usg.last_auto_date[0]) return 0;
    time_t now = time(NULL);
    struct tm lt;
    if (!localtime_r(&now, &lt) || lt.tm_year + 1900 < 2026) return 0;
    char today[16];
    snprintf(today, sizeof(today), "%04d-%02d-%02d", lt.tm_year + 1900, lt.tm_mon + 1, lt.tm_mday);
    return strcmp(g_usg.last_auto_date, today) == 0;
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

static int stk_send_reply(const char *msg)
{
    if (!msg) return -1;
    if (g_stk_fd < 0) stk_try_connect();
    if (g_stk_fd < 0) return -1;
    size_t len = strlen(msg);
    ssize_t w = write(g_stk_fd, msg, len);
    if (w <= 0) {
        close(g_stk_fd);
        g_stk_fd = -1;
        stk_try_connect();
        if (g_stk_fd >= 0) w = write(g_stk_fd, msg, len);
    }
    return (w > 0) ? 0 : -1;
}

static int stk_poll_read(ui_nav_t *nv, uint32_t now_ms)
{
    if (g_stk_fd < 0) return 0;
    char buf[2048];
    ssize_t n = read(g_stk_fd, buf, sizeof(buf) - 1);
    if (n == 0 || (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
        close(g_stk_fd);
        g_stk_fd = -1;
        if (nv->stk_open) {
            nv->stk_open = 0;
            memset(nv->stk_pin, 0, sizeof(nv->stk_pin));
            return 1;
        }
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

    /* Bottom buttons: 关闭 / 删除 / 回复 / 查看 */
    gfx_round_rect(g, 18, 368, 64, 42, 13, RGB(30, 41, 59), 235, th->txt_sub, 90);
    gfx_text_vcenter(g, FONT_UI, 13, 50, 389, "关闭", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 18, 368, 64, 42, ACT_SMS_POPUP_CLOSE, 0);

    gfx_round_rect(g, 88, 368, 64, 42, 13, RGB(220, 38, 38), 235, RGB(255, 255, 255), 45);
    gfx_text_vcenter(g, FONT_UI, 13, 120, 389, "删除", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 88, 368, 64, 42, ACT_SMS_POPUP_DEL, 0);

    gfx_round_rect(g, 158, 368, 70, 42, 13, RGB(16, 185, 129), 240, RGB(255, 255, 255), 50);
    gfx_text_vcenter(g, FONT_UI, 13, 193, 389, "回复", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 158, 368, 70, 42, ACT_SMS_REPLY_OPEN, -1);

    gfx_round_rect(g, 234, 368, 68, 42, 13, th->accent, 235, th->accent, 255);
    gfx_text_vcenter(g, FONT_UI, 13, 268, 389, "查看", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 234, 368, 68, 42, ACT_SMS_POPUP_OPEN, 0);
}

static void draw_sms_reply_modal(gfx_ctx_t *g, const gfx_theme_t *th)
{
    gfx_set_offset(g, 0, 0);
    gfx_reset_clip(g);
    gfx_fill_rect(g, 0, 0, GFX_W, GFX_H, RGB(4, 6, 14), 230);
    gfx_hit_clear(g);

    gfx_glass_card(g, 8, 14, 304, 452, 20, 1);

    /* Header */
    char hdr[64], hdr_fit[64];
    snprintf(hdr, sizeof(hdr), "回复 %s", g_sms_reply_to[0] ? g_sms_reply_to : "未知号码");
    utf8_fit_px(hdr_fit, sizeof(hdr_fit), hdr, FONT_UI, 14, 210);
    gfx_text_vcenter(g, FONT_UI, 14, 20, 35, hdr_fit, th->accent, 255, ALIGN_LEFT);

    gfx_round_rect(g, 244, 22, 58, 26, 12, RGB(30, 41, 59), 235, th->txt_sub, 85);
    gfx_text_vcenter(g, FONT_UI, 12, 273, 35, "关闭", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 240, 18, 66, 34, ACT_SMS_REPLY_CLOSE, 0);

    /* Input Preview Box */
    gfx_round_rect(g, 18, 56, 284, 48, 12, RGB(15, 23, 42), 240, RGB(56, 189, 248), 115);
    if (g_sms_reply_buf[0]) {
        char pbuf[168], pfit[168];
        snprintf(pbuf, sizeof(pbuf), "%s_", g_sms_reply_buf);
        utf8_fit_px(pfit, sizeof(pfit), pbuf, FONT_UI, 13, 218);
        gfx_text_vcenter(g, FONT_UI, 13, 26, 80, pfit, th->txt_main, 255, ALIGN_LEFT);
        gfx_round_rect(g, 250, 67, 46, 26, 10, RGB(51, 65, 85), 220, th->txt_sub, 80);
        gfx_text_vcenter(g, FONT_UI, 11, 273, 80, "清空", th->txt_sub, 245, ALIGN_CENTER);
        gfx_hit_add(g, 246, 60, 54, 40, ACT_SMS_REPLY_CLR, 0);
    } else {
        gfx_text_vcenter(g, FONT_UI, 12, 160, 80, "点选短语或用键盘输入回复内容", th->txt_muted, 215, ALIGN_CENTER);
    }

    /* Mode Tabs: 常用短语 | 数字键盘 | 字母键盘 */
    static const char *TABS[3] = { "常用短语", "数字键盘", "字母键盘" };
    for (int t = 0; t < 3; t++) {
        int tx = 18 + t * 96;
        int act = (g_sms_reply_tab == t);
        gfx_round_rect(g, tx, 112, 92, 30, 12,
                       act ? th->accent : RGB(30, 41, 59),
                       act ? 235 : 200,
                       act ? RGB(255, 255, 255) : th->txt_sub, act ? 90 : 45);
        gfx_text_vcenter(g, FONT_UI, 12, tx + 46, 127, TABS[t],
                         act ? RGB(255, 255, 255) : th->txt_sub, 255, ALIGN_CENTER);
        gfx_hit_add(g, tx, 110, 92, 34, ACT_SMS_REPLY_TAB, t);
    }

    /* Content Area (y=150..396) */
    if (g_sms_reply_tab == 0) {
        for (int i = 0; i < 10; i++) {
            int col = i % 2;
            int row = i / 2;
            int bx = 18 + col * 146;
            int by = 152 + row * 49;
            int sel = (g_sms_reply_buf[0] && !strcmp(g_sms_reply_buf, SMS_REPLY_PRESETS[i].value));
            gfx_round_rect(g, bx, by, 138, 42, 12,
                           sel ? RGB(14, 116, 144) : RGB(30, 41, 59),
                           sel ? 240 : 215,
                           sel ? RGB(56, 189, 248) : RGB(255, 255, 255),
                           sel ? 190 : 40);
            char lbl_fit[40];
            utf8_fit_px(lbl_fit, sizeof(lbl_fit), SMS_REPLY_PRESETS[i].label, FONT_UI, 12, 124);
            gfx_text_vcenter(g, FONT_UI, 12, bx + 69, by + 21, lbl_fit,
                             sel ? RGB(255, 255, 255) : th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, bx, by, 138, 42, ACT_SMS_REPLY_PRESET, i);
        }
    } else if (g_sms_reply_tab == 1) {
        static const char *NKEYS[12] = { "1","2","3","4","5","6","7","8","9","*","0","⌫" };
        for (int i = 0; i < 12; i++) {
            int col = i % 3;
            int row = i / 3;
            int bx = 18 + col * 97;
            int by = 152 + row * 61;
            int is_bs = (i == 11);
            gfx_round_rect(g, bx, by, 90, 53, 14,
                           is_bs ? RGB(127, 29, 29) : RGB(30, 41, 59),
                           225, RGB(255, 255, 255), is_bs ? 60 : 40);
            gfx_text_vcenter(g, FONT_UI, is_bs ? 18 : 20, bx + 45, by + 26, NKEYS[i],
                             is_bs ? RGB(254, 202, 202) : th->txt_main, 255, ALIGN_CENTER);
            if (is_bs)
                gfx_hit_add(g, bx, by, 90, 53, ACT_SMS_REPLY_BS, 0);
            else
                gfx_hit_add(g, bx, by, 90, 53, ACT_SMS_REPLY_CHAR, (int)(unsigned char)NKEYS[i][0]);
        }
    } else {
        static const char *R0 = "QWERTYUIOP";
        static const char *R1 = "ASDFGHJKL";
        static const char *R2 = "ZXCVBNM";
        for (int i = 0; i < 10; i++) {
            int bx = 16 + i * 29;
            int by = 160;
            char ks[2] = { R0[i], '\\0' };
            gfx_round_rect(g, bx, by, 26, 46, 8, RGB(30, 41, 59), 225, RGB(255, 255, 255), 40);
            gfx_text_vcenter(g, FONT_UI, 13, bx + 13, by + 23, ks, th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, bx, by, 26, 46, ACT_SMS_REPLY_CHAR, (int)(unsigned char)R0[i]);
        }
        for (int i = 0; i < 9; i++) {
            int bx = 30 + i * 29;
            int by = 216;
            char ks[2] = { R1[i], '\\0' };
            gfx_round_rect(g, bx, by, 26, 46, 8, RGB(30, 41, 59), 225, RGB(255, 255, 255), 40);
            gfx_text_vcenter(g, FONT_UI, 13, bx + 13, by + 23, ks, th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, bx, by, 26, 46, ACT_SMS_REPLY_CHAR, (int)(unsigned char)R1[i]);
        }
        for (int i = 0; i < 7; i++) {
            int bx = 24 + i * 31;
            int by = 272;
            char ks[2] = { R2[i], '\\0' };
            gfx_round_rect(g, bx, by, 28, 46, 8, RGB(30, 41, 59), 225, RGB(255, 255, 255), 40);
            gfx_text_vcenter(g, FONT_UI, 13, bx + 14, by + 23, ks, th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, bx, by, 28, 46, ACT_SMS_REPLY_CHAR, (int)(unsigned char)R2[i]);
        }
        gfx_round_rect(g, 241, 272, 60, 46, 10, RGB(127, 29, 29), 225, RGB(248, 113, 113), 85);
        gfx_text_vcenter(g, FONT_UI, 15, 271, 295, "⌫", RGB(254, 202, 202), 255, ALIGN_CENTER);
        gfx_hit_add(g, 241, 272, 60, 46, ACT_SMS_REPLY_BS, 0);

        /* Bottom row: 空格 | # | 0 | 1 */
        gfx_round_rect(g, 18, 330, 128, 44, 10, RGB(30, 41, 59), 225, RGB(255, 255, 255), 40);
        gfx_text_vcenter(g, FONT_UI, 12, 82, 352, "空格", th->txt_sub, 255, ALIGN_CENTER);
        gfx_hit_add(g, 18, 330, 128, 44, ACT_SMS_REPLY_CHAR, (int)' ');

        static const char *EXT[3] = { "#", "0", "1" };
        for (int i = 0; i < 3; i++) {
            int bx = 154 + i * 50;
            gfx_round_rect(g, bx, 330, 44, 44, 10, RGB(30, 41, 59), 225, RGB(255, 255, 255), 40);
            gfx_text_vcenter(g, FONT_UI, 14, bx + 22, 352, EXT[i], th->txt_main, 255, ALIGN_CENTER);
            gfx_hit_add(g, bx, 330, 44, 44, ACT_SMS_REPLY_CHAR, (int)(unsigned char)EXT[i][0]);
        }
    }

    /* Footer: 取消 | 发送短信 */
    gfx_round_rect(g, 18, 406, 90, 46, 14, RGB(30, 41, 59), 235, th->txt_sub, 90);
    gfx_text_vcenter(g, FONT_UI, 14, 63, 429, "取消", th->txt_main, 255, ALIGN_CENTER);
    gfx_hit_add(g, 18, 406, 90, 46, ACT_SMS_REPLY_CLOSE, 0);

    gfx_round_rect(g, 116, 406, 186, 46, 14,
                   g_sms_reply_sending ? RGB(71, 85, 105) : RGB(16, 185, 129),
                   240, RGB(255, 255, 255), 55);
    gfx_text_vcenter(g, FONT_UI, 14, 209, 429,
                     g_sms_reply_sending ? "正在发送..." : "发送短信",
                     RGB(255, 255, 255), 255, ALIGN_CENTER);
    if (!g_sms_reply_sending)
        gfx_hit_add(g, 116, 406, 186, 46, ACT_SMS_REPLY_SEND, 0);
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

static int draw_sub_cellopt(gfx_ctx_t *g, const u60_state_t *s, const gfx_theme_t *th)
{
    (void)s;
    cellopt_load_state(0);
    int y = 70;
    int is_locked = !strcmp(g_co.mode, "locked");
    int is_opt = g_co.optimizing;

    /* Card 1: Location + Recommended Cell + External Speedtest Reference (h=132) */
    gfx_glass_card(g, 10, y, 300, 132, 16, is_locked || is_opt);
    {
        uint32_t bcol = is_opt ? RGB(217, 119, 6) : (is_locked ? RGB(22, 163, 74) : RGB(37, 99, 235));
        const char *btxt = is_opt ? "寻优测速中" : (is_locked ? "已择优锁定" : "自动选频中");
        gfx_round_rect(g, 20, y + 11, 86, 24, 12, bcol, 235, RGB(255, 255, 255), 50);
        gfx_text_vcenter(g, FONT_UI, 11, 63, y + 23, btxt, RGB(255, 255, 255), 255, ALIGN_CENTER);

        char loc[64], loc_fit[64];
        snprintf(loc, sizeof(loc), "位置: %s", g_co.city[0] ? g_co.city : "定位中...");
        utf8_fit_px(loc_fit, sizeof(loc_fit), loc, FONT_UI, 12, 184);
        gfx_text_vcenter(g, FONT_UI, 12, 298, y + 23, loc_fit, RGB(253, 224, 71), 255, ALIGN_RIGHT);
    }

    {
        char rec[64], rec_fit[64];
        if (g_co.rec_label[0])
            snprintf(rec, sizeof(rec), "推荐: %s", g_co.rec_label);
        else
            snprintf(rec, sizeof(rec), "尚未执行小区测速");
        utf8_fit_px(rec_fit, sizeof(rec_fit), rec, FONT_UI, 13, 194);
        gfx_text_vcenter(g, FONT_UI, 13, 20, y + 58, rec_fit, th->txt_main, 255, ALIGN_LEFT);

        char sp[24];
        if (g_co.rec_dl[0])
            snprintf(sp, sizeof(sp), "%sM", g_co.rec_dl);
        else
            snprintf(sp, sizeof(sp), "--");
        gfx_text_vcenter(g, FONT_UI, 20, 298, y + 58, sp,
                         g_co.rec_dl[0] ? RGB(52, 211, 153) : th->txt_muted, 255, ALIGN_RIGHT);
    }

    {
        char rf[96], rf_fit[96];
        snprintf(rf, sizeof(rf), "%s · %s (%dM) · RSRP %s · SINR %s",
                 g_co.live_rat[0] ? g_co.live_rat : "5G",
                 g_co.live_band[0] ? g_co.live_band : "-",
                 g_co.live_bw,
                 g_co.live_rsrp[0] ? g_co.live_rsrp : "-",
                 g_co.live_sinr[0] ? g_co.live_sinr : "-");
        utf8_fit_px(rf_fit, sizeof(rf_fit), rf, FONT_UI, 11, 278);
        gfx_text_vcenter(g, FONT_UI, 11, 20, y + 86, rf_fit, RGB(125, 211, 252), 245, ALIGN_LEFT);
    }

    {
        char ext[96], ext_fit[96];
        if (g_co.ext_dl[0])
            snprintf(ext, sizeof(ext), "外网测速: %s %sM (峰%sM)",
                     g_co.ext_node[0] ? g_co.ext_node : "cnspeed",
                     g_co.ext_dl, g_co.ext_peak[0] ? g_co.ext_peak : g_co.ext_dl);
        else if (g_co.updated[0])
            snprintf(ext, sizeof(ext), "更新 %s · 默认自动选频", g_co.updated);
        else
            snprintf(ext, sizeof(ext), "默认自动选频 · 点击下方手动择优锁定");
        utf8_fit_px(ext_fit, sizeof(ext_fit), ext, FONT_UI, 11, 278);
        gfx_text_vcenter(g, FONT_UI, 11, 20, y + 110, ext_fit, th->txt_sub, 235, ALIGN_LEFT);
    }
    y += 140;

    /* Action Row (h=40) */
    gfx_round_rect(g, 10, y, 146, 40, 12,
                   is_opt ? RGB(71, 85, 105) : th->accent,
                   235, RGB(255, 255, 255), 55);
    gfx_text_vcenter(g, FONT_UI, 13, 83, y + 20,
                     is_opt ? "正在测速..." : "一键择优测速",
                     RGB(255, 255, 255), 255, ALIGN_CENTER);
    if (!is_opt) gfx_hit_add(g, 10, y, 146, 40, ACT_CELLOPT_RUN, 0);

    if (is_locked) {
        gfx_round_rect(g, 164, y, 146, 40, 12, RGB(220, 38, 38), 230, RGB(255, 255, 255), 50);
        gfx_text_vcenter(g, FONT_UI, 13, 237, y + 20, "取消锁定", RGB(255, 255, 255), 255, ALIGN_CENTER);
        gfx_hit_add(g, 164, y, 146, 40, ACT_CELLOPT_UNLOCK, 0);
    } else {
        gfx_round_rect(g, 164, y, 146, 40, 12, RGB(51, 65, 85), 230, th->txt_sub, 85);
        gfx_text_vcenter(g, FONT_UI, 13, 237, y + 20, "刷新状态", th->txt_main, 255, ALIGN_CENTER);
        gfx_hit_add(g, 164, y, 146, 40, ACT_CELLOPT_REFRESH, 0);
    }
    y += 48;

    /* Card 2: Candidate Speedtest Results & Recommended Cell List */
    int cnt = g_co.cand_cnt;
    if (cnt > 6) cnt = 6;
    int card_h = cnt > 0 ? (34 + cnt * 56) : 84;
    gfx_glass_card(g, 10, y, 300, card_h, 16, 0);
    gfx_text_vcenter(g, FONT_UI, 12, 20, y + 17, "小区测速结果与推荐 (点击可切换)", th->txt_sub, 240, ALIGN_LEFT);

    if (cnt <= 0) {
        gfx_text_vcenter(g, FONT_UI, 12, 160, y + 54,
                         "点击「一键择优测速」评估附近 5G 小区",
                         th->txt_muted, 235, ALIGN_CENTER);
    } else {
        for (int i = 0; i < cnt; i++) {
            const cellopt_cand_t *c = &g_co.cands[i];
            int ry = y + 32 + i * 56;
            if (i > 0)
                gfx_fill_rect(g, 20, ry, 280, 1, RGB(255, 255, 255), 22);

            int ok = !strcmp(c->status, "ok");
            char l1[64], l1_fit[64];
            snprintf(l1, sizeof(l1), "%s%s", c->selected ? "★ " : "", c->label[0] ? c->label : "5G 小区");
            utf8_fit_px(l1_fit, sizeof(l1_fit), l1, FONT_UI, 12, 198);
            gfx_text_vcenter(g, FONT_UI, 12, 20, ry + 19, l1_fit,
                             c->selected ? RGB(74, 222, 128) : th->txt_main, 255, ALIGN_LEFT);

            if (ok) {
                char r1[24];
                snprintf(r1, sizeof(r1), "%s Mbps", c->dl[0] ? c->dl : "0");
                gfx_text_vcenter(g, FONT_UI, 13, 298, ry + 19, r1,
                                 c->selected ? RGB(52, 211, 153) : th->txt_main, 255, ALIGN_RIGHT);
            } else {
                gfx_text_vcenter(g, FONT_UI, 11, 298, ry + 19, "无法驻留", th->txt_muted, 225, ALIGN_RIGHT);
            }

            char l2[80], l2_fit[80];
            snprintf(l2, sizeof(l2), "%s · %dM · %s/%s",
                     c->band[0] ? c->band : "-", c->bw,
                     c->rsrp[0] ? c->rsrp : "-", c->sinr[0] ? c->sinr : "-");
            utf8_fit_px(l2_fit, sizeof(l2_fit), l2, FONT_UI, 10, 184);
            gfx_text_vcenter(g, FONT_UI, 10, 20, ry + 40, l2_fit, th->txt_sub, 225, ALIGN_LEFT);

            if (ok) {
                char r2[36];
                snprintf(r2, sizeof(r2), "Ping %sms · 分%s", c->ping[0] ? c->ping : "-", c->score[0] ? c->score : "-");
                gfx_text_vcenter(g, FONT_UI, 10, 298, ry + 40, r2, RGB(125, 211, 252), 235, ALIGN_RIGHT);
                if (!is_opt)
                    gfx_hit_add(g, 10, ry, 300, 56, ACT_CELLOPT_LOCK_IDX, i);
            }
        }
    }
    return y + card_h + 12;
}

static void usage_draw_bar(gfx_ctx_t *g, int x, int y, int w, int h, int rem_pct, uint32_t fg)
{
    gfx_round_rect(g, x, y, w, h, h / 2, RGB(30, 41, 59), 210, RGB(255, 255, 255), 25);
    int pct = rem_pct;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    int fw = (w * pct) / 100;
    if (fw > 0 && fw < h) fw = h;
    if (fw > 0)
        gfx_round_rect(g, x, y, fw, h, h / 2, fg, 235, fg, 255);
}

static void usage_draw_3col(gfx_ctx_t *g, int y, const char *tot, const char *used,
                            const char *rem, uint32_t rem_col, const gfx_theme_t *th)
{
    gfx_fill_rect(g, 113, y + 5, 1, 28, RGB(255, 255, 255), 32);
    gfx_fill_rect(g, 207, y + 5, 1, 28, RGB(255, 255, 255), 32);

    gfx_text_vcenter(g, FONT_UI, 10, 66,  y + 8, "总量", th->txt_muted, 215, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 10, 160, y + 8, "已用", th->txt_muted, 215, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 10, 254, y + 8, "剩余", th->txt_muted, 215, ALIGN_CENTER);

    gfx_text_vcenter(g, FONT_UI, 13, 66,  y + 25, (tot && tot[0]) ? tot : "--", th->txt_main, 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 13, 160, y + 25, (used && used[0]) ? used : "--", RGB(253, 224, 71), 250, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 13, 254, y + 25, (rem && rem[0]) ? rem : "--", rem_col, 255, ALIGN_CENTER);
}

static int draw_sub_usage(gfx_ctx_t *g, const u60_state_t *s, const gfx_theme_t *th)
{
    (void)s;
    usage_load_state(0);
    int y = 70;
    int is_q = g_usg.querying;

    /* Card 1: Balance & Monthly Spend + Free SMS Query Button (h=98) */
    gfx_glass_card(g, 10, y, 300, 98, 16, g_usg.ok || is_q);
    {
        char cpill[48];
        snprintf(cpill, sizeof(cpill), "%s · %s",
                 g_usg.carrier[0] ? g_usg.carrier : "运营商",
                 g_usg.dest[0] ? g_usg.dest : "10086");
        gfx_text_vcenter(g, FONT_UI, 12, 22, y + 22, cpill, RGB(125, 211, 252), 245, ALIGN_LEFT);

        int done_today = usage_is_done_today();
        gfx_round_rect(g, 212, y + 9, 88, 26, 13,
                       is_q ? RGB(71, 85, 105) : (done_today ? RGB(51, 65, 85) : th->accent),
                       235, RGB(255, 255, 255), done_today ? 35 : 55);
        gfx_text_vcenter(g, FONT_UI, 11, 256, y + 22,
                         is_q ? "查询中..." : (done_today ? "今日已查" : "更新查询"),
                         done_today && !is_q ? th->txt_sub : RGB(255, 255, 255), 255, ALIGN_CENTER);
        if (!is_q) gfx_hit_add(g, 206, y + 5, 98, 34, ACT_USAGE_QUERY, 0);
    }

    if (g_usg.fee_bal[0]) {
        char bal[32];
        snprintf(bal, sizeof(bal), "¥%s", g_usg.fee_bal);
        gfx_text_vcenter(g, FONT_UI, 24, 22, y + 60, bal, RGB(52, 211, 153), 255, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 11, 22, y + 83, "当前话费余额", th->txt_muted, 220, ALIGN_LEFT);
    } else {
        gfx_text_vcenter(g, FONT_UI, 14, 22, y + 62,
                         g_usg.err[0] ? g_usg.err : "点击右上角「更新查询」获取",
                         g_usg.err[0] ? RGB(252, 165, 165) : th->txt_muted, 240, ALIGN_LEFT);
    }

    if (g_usg.fee_used[0]) {
        char used[36];
        snprintf(used, sizeof(used), "本月消费 ¥%s", g_usg.fee_used);
        gfx_text_vcenter(g, FONT_UI, 12, 298, y + 56, used, RGB(253, 224, 71), 250, ALIGN_RIGHT);
    }
    if (g_usg.updated[0]) {
        char upd[32];
        snprintf(upd, sizeof(upd), "更新于 %s", g_usg.updated);
        gfx_text_vcenter(g, FONT_UI, 11, 298, y + 80, upd, th->txt_muted, 215, ALIGN_RIGHT);
    }
    y += 106;

    /* Card 2: Domestic General Data (h=110, 3-col: 总量/已用/剩余) */
    gfx_glass_card(g, 10, y, 300, 110, 16, 0);
    gfx_text_vcenter(g, FONT_UI, 13, 22, y + 19, "国内通用流量", th->txt_main, 255, ALIGN_LEFT);
    if (g_usg.gen_pct >= 0) {
        char pct[24];
        snprintf(pct, sizeof(pct), "剩余 %d%%", g_usg.gen_pct);
        gfx_text_vcenter(g, FONT_UI, 12, 298, y + 19, pct, RGB(56, 189, 248), 250, ALIGN_RIGHT);
    }
    usage_draw_bar(g, 22, y + 34, 276, 8, g_usg.gen_pct >= 0 ? g_usg.gen_pct : 0, RGB(14, 165, 233));
    usage_draw_3col(g, y + 48, g_usg.gen_total, g_usg.gen_used, g_usg.gen_rem, RGB(56, 189, 248), th);
    {
        char loc[72], loc_fit[72];
        snprintf(loc, sizeof(loc), "本机统计: 今日 %s · 本月 %s",
                 g_usg.local_today[0] ? g_usg.local_today : "-",
                 g_usg.local_month[0] ? g_usg.local_month : "-");
        utf8_fit_px(loc_fit, sizeof(loc_fit), loc, FONT_UI, 11, 276);
        gfx_text_vcenter(g, FONT_UI, 11, 22, y + 94, loc_fit, th->txt_muted, 215, ALIGN_LEFT);
    }
    y += 118;

    /* Card 3: Directional / Exclusive Data (shown when carrier reports it, h=90) */
    if (g_usg.dir_has) {
        gfx_glass_card(g, 10, y, 300, 90, 16, 0);
        gfx_text_vcenter(g, FONT_UI, 13, 22, y + 19, "定向 / 专属流量", th->txt_main, 255, ALIGN_LEFT);
        if (g_usg.dir_pct >= 0) {
            char dp[24];
            snprintf(dp, sizeof(dp), "剩余 %d%%", g_usg.dir_pct);
            gfx_text_vcenter(g, FONT_UI, 12, 298, y + 19, dp, RGB(192, 132, 252), 250, ALIGN_RIGHT);
        }
        usage_draw_bar(g, 22, y + 34, 276, 8, g_usg.dir_pct >= 0 ? g_usg.dir_pct : 0, RGB(168, 85, 247));
        usage_draw_3col(g, y + 48, g_usg.dir_total, g_usg.dir_used, g_usg.dir_rem, RGB(192, 132, 252), th);
        y += 98;
    }

    /* Card 4: Voice Minutes (adaptive: 3-col bar vs honest carrier-not-returned state) */
    if (g_usg.voice_used[0] || g_usg.voice_rem[0]) {
        int vh = g_usg.voice_note[0] ? 110 : 90;
        gfx_glass_card(g, 10, y, 300, vh, 16, 0);
        gfx_text_vcenter(g, FONT_UI, 13, 22, y + 19,
                         !strcmp(g_usg.voice_src, "plan") ? "国内语音 (套餐估算)" : "国内语音通话",
                         th->txt_main, 255, ALIGN_LEFT);
        if (g_usg.voice_pct >= 0) {
            char vp[24];
            snprintf(vp, sizeof(vp), "剩余 %d%%", g_usg.voice_pct);
            gfx_text_vcenter(g, FONT_UI, 12, 298, y + 19, vp, RGB(52, 211, 153), 250, ALIGN_RIGHT);
        }
        usage_draw_bar(g, 22, y + 34, 276, 8, g_usg.voice_pct >= 0 ? g_usg.voice_pct : 0, RGB(16, 185, 129));
        {
            char vt[28] = "", vu[28] = "", vr[28] = "";
            if (g_usg.voice_total[0]) snprintf(vt, sizeof(vt), "%s分", g_usg.voice_total);
            if (g_usg.voice_used[0])  snprintf(vu, sizeof(vu), "%s分", g_usg.voice_used);
            if (g_usg.voice_rem[0])   snprintf(vr, sizeof(vr), "%s分", g_usg.voice_rem);
            usage_draw_3col(g, y + 48, vt, vu, vr, RGB(52, 211, 153), th);
        }
        if (g_usg.voice_note[0]) {
            char vn_fit[120];
            utf8_fit_px(vn_fit, sizeof(vn_fit), g_usg.voice_note, FONT_UI, 11, 276);
            gfx_text_vcenter(g, FONT_UI, 11, 22, y + 94, vn_fit, th->txt_muted, 215, ALIGN_LEFT);
        }
        y += vh + 8;
    } else {
        gfx_glass_card(g, 10, y, 300, 74, 16, 0);
        gfx_text_vcenter(g, FONT_UI, 13, 22, y + 18, "国内语音通话", th->txt_main, 255, ALIGN_LEFT);
        gfx_text_vcenter(g, FONT_UI, 11, 298, y + 18,
                         g_usg.ok ? "运营商未下发" : "待查询",
                         g_usg.ok ? RGB(251, 191, 36) : th->txt_muted, 240, ALIGN_RIGHT);
        {
            char vn_fit[120], lv[64];
            utf8_fit_px(vn_fit, sizeof(vn_fit),
                        g_usg.voice_note[0] ? g_usg.voice_note : "点击右上角「更新查询」获取",
                        FONT_UI, 12, 276);
            gfx_text_vcenter(g, FONT_UI, 12, 22, y + 41, vn_fit, th->txt_sub, 235, ALIGN_LEFT);
            snprintf(lv, sizeof(lv), "本机本月主叫: %d 分钟 (%d 通)",
                     g_usg.local_voice_min, g_usg.local_voice_calls);
            gfx_text_vcenter(g, FONT_UI, 11, 22, y + 60, lv, th->txt_muted, 215, ALIGN_LEFT);
        }
        y += 82;
    }

    gfx_text_vcenter(g, FONT_UI, 10, 160, y + 8,
                     "套餐余量每天仅执行一次查询 · 防止重复发短信",
                     th->txt_muted, 210, ALIGN_CENTER);
    return y + 24;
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
    if (g_sms_reply_open)
        draw_sms_reply_modal(g, th);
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
            sms_delete_ids_async(s->sms[0].ids[0] ? s->sms[0].ids : s->sms[0].id);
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
        char ids[1024] = "";
        int cnt = 0;
        int lim = s->sms_n > 64 ? 64 : s->sms_n;
        for (int i = 0; i < lim; i++) {
            const char *did = s->sms[i].ids[0] ? s->sms[i].ids : s->sms[i].id;
            if ((g_sms_sel_mask & (1ULL << i)) && did[0]) {
                if (ids[0] && strlen(ids) + 1 < sizeof(ids)) strcat(ids, ",");
                if (strlen(ids) + strlen(did) + 1 < sizeof(ids)) {
                    strcat(ids, did);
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
    case ACT_SMS_REPLY_OPEN: {
        u60_sms_t fb_sms;
        const u60_sms_t *slist = NULL;
        int scnt = get_sms_items_view(s, &fb_sms, &slist);
        const char *sdr = "";
        if (param >= 0 && param < scnt && slist)
            sdr = slist[param].sender;
        else if (s->sms_n > 0 && s->sms[0].sender[0])
            sdr = s->sms[0].sender;
        else if (s->sms_latest_sender[0])
            sdr = s->sms_latest_sender;
        if (!sdr || !*sdr) {
            show_toast(nv, "未获取到发件人号码", now_ms);
            break;
        }
        nv->sms_popup_open = 0;
        snprintf(g_sms_reply_to, sizeof(g_sms_reply_to), "%s", sdr);
        g_sms_reply_buf[0] = '\\0';
        g_sms_reply_tab = 0;
        g_sms_reply_sending = 0;
        g_sms_reply_open = 1;
        break;
    }
    case ACT_SMS_REPLY_CLOSE:
        g_sms_reply_open = 0;
        g_sms_reply_sending = 0;
        break;
    case ACT_SMS_REPLY_TAB:
        if (param >= 0 && param <= 2) g_sms_reply_tab = param;
        break;
    case ACT_SMS_REPLY_PRESET:
        if (param >= 0 && param < 10)
            snprintf(g_sms_reply_buf, sizeof(g_sms_reply_buf), "%s", SMS_REPLY_PRESETS[param].value);
        break;
    case ACT_SMS_REPLY_CHAR: {
        size_t bl = strlen(g_sms_reply_buf);
        if (bl + 1 < sizeof(g_sms_reply_buf) && param > 0 && param < 127) {
            g_sms_reply_buf[bl] = (char)param;
            g_sms_reply_buf[bl + 1] = '\\0';
        }
        break;
    }
    case ACT_SMS_REPLY_BS:
        sms_utf8_pop_char(g_sms_reply_buf);
        break;
    case ACT_SMS_REPLY_CLR:
        g_sms_reply_buf[0] = '\\0';
        break;
    case ACT_SMS_REPLY_SEND:
        if (!g_sms_reply_buf[0]) {
            show_toast(nv, "请先选择短语或输入内容", now_ms);
            break;
        }
        if (!g_sms_reply_sending) {
            g_sms_reply_sending = 1;
            sms_send_async(g_sms_reply_to, g_sms_reply_buf);
            show_toast(nv, "正在发送短信...", now_ms);
        }
        break;
    case ACT_SMS_DETAIL_DEL: {
        u60_sms_t fb_sms;
        const u60_sms_t *slist = NULL;
        int scnt = get_sms_items_view(s, &fb_sms, &slist);
        if (param >= 0 && param < scnt && slist && slist[param].id[0]) {
            sms_delete_ids_async(slist[param].ids[0] ? slist[param].ids : slist[param].id);
            g_sms_refresh_at = now_ms + 1600;
            nv->subpage = SUB_SMS;
            nv->scroll_y = nv->sms_list_scroll_y;
            show_toast(nv, "正在删除该短信...", now_ms);
        } else {
            show_toast(nv, "未找到可删除的短信 ID", now_ms);
        }
        break;
    }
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
        char cmd[32];
        snprintf(cmd, sizeof(cmd), "MENU_SEL %d\\n", param);
        if (stk_send_reply(cmd) < 0) {
            show_toast(nv, "SIM 卡应用服务未就绪，请稍后重试", now_ms);
        } else {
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
    case ACT_CELLOPT_RUN:
        cellopt_ctl_async("optimize", "--force");
        g_co_loaded_at = 0;
        show_toast(nv, "正在寻优测速 (约 60 秒)...", now_ms);
        break;
    case ACT_CELLOPT_UNLOCK:
        cellopt_ctl_async("unlock", "小屏手动取消锁定");
        g_co_loaded_at = 0;
        show_toast(nv, "已取消 5G 小区锁定", now_ms);
        break;
    case ACT_CELLOPT_REFRESH:
        cellopt_ctl_async("refresh-ui", NULL);
        g_co_loaded_at = 0;
        show_toast(nv, "正在刷新小区状态...", now_ms);
        break;
    case ACT_CELLOPT_LOCK_IDX: {
        char idxbuf[12];
        snprintf(idxbuf, sizeof(idxbuf), "%d", param);
        cellopt_ctl_async("lock-idx", idxbuf);
        g_co_loaded_at = 0;
        show_toast(nv, "正在切换目标小区...", now_ms);
        break;
    }
    case ACT_USAGE_QUERY:
        usage_load_state(1);
        if (usage_is_done_today()) {
            usage_ctl_async("refresh-ui");
            show_toast(nv, "今日已查询套餐余量，每天仅执行一次", now_ms);
        } else {
            usage_ctl_async("query");
            g_usg_loaded_at = 0;
            show_toast(nv, "已发查询短信，约 10-20 秒更新...", now_ms);
        }
        break;
    case ACT_USAGE_REFRESH:
        usage_ctl_async("refresh-ui");
        g_usg_loaded_at = 0;
        break;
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

sms_detail_end_anchor = '    return y + body_h + 18;\n}'
assert sms_detail_end_anchor in s, "missing draw_sub_sms_detail end anchor"
old_wlines = '    static char wlines[96][128];\n    int nl = utf8_wrap_lines(m->text[0] ? m->text : "(空短信)", FONT_UI, 13, 274, wlines, 96);'
assert old_wlines in s, "missing draw_sub_sms_detail wlines anchor"
s = s.replace(old_wlines, '    static char wlines[160][128]; /* u60-sms-merge-v1 */\n    int nl = utf8_wrap_lines(m->text[0] ? m->text : "(空短信)", FONT_UI, 13, 274, wlines, 160);', 1)
s = s.replace(sms_detail_end_anchor, '''    int y2 = y + body_h + 10;
    gfx_round_rect(g, 10, y2, 188, 40, 13, RGB(14, 116, 144), 240, RGB(56, 189, 248), 110);
    gfx_text_vcenter(g, FONT_UI, 13, 104, y2 + 20, "快捷回复", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 10, y2, 188, 40, ACT_SMS_REPLY_OPEN, idx);

    gfx_round_rect(g, 206, y2, 104, 40, 13, RGB(185, 28, 28), 235, RGB(248, 113, 113), 85);
    gfx_text_vcenter(g, FONT_UI, 13, 258, y2 + 20, "删除短信", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_hit_add(g, 206, y2, 104, 40, ACT_SMS_DETAIL_DEL, idx);
    return y2 + 52;
}''', 1)

title_anchor = '    case SUB_BARK:      title = "消息推送"; break;'
assert title_anchor in s, "missing SUB_BARK title anchor"
s = s.replace(title_anchor, '    case SUB_BARK:      title = "消息推送"; break;\n    case SUB_USAGE:     title = "话费与套餐余量"; break;\n    case SUB_CELLOPT:   title = "智能择优锁小区"; break;\n    case SUB_WEATHER:   title = "天气预报"; break;\n    case SUB_STK:       title = "SIM 卡应用 (STK)"; break;\n    case SUB_DIALER:    title = "拨号盘"; break;', 1)

disp_anchor = "    case SUB_VOICE_LOG:  end_y = draw_sub_voice_log(g, s, nv, th); break;"
assert disp_anchor in s, "missing SUB_VOICE_LOG dispatch anchor"
s = s.replace(disp_anchor, "    case SUB_VOICE_LOG:  end_y = draw_sub_voice_log(g, s, nv, th); break;\n    case SUB_USAGE:      end_y = draw_sub_usage(g, s, th); break;\n    case SUB_CELLOPT:    end_y = draw_sub_cellopt(g, s, th); break;\n    case SUB_WEATHER:    end_y = draw_sub_weather(g, th); break;\n    case SUB_STK:        end_y = draw_sub_stk(g, s, th); break;\n    case SUB_DIALER:     end_y = draw_sub_dialer(g, s, nv, th); break;", 1)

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

    /* Card 7: Smart 5G Cell Optimizer (y=634, h=74) */
    cellopt_load_state(0);
    gfx_glass_card(g, 10, 634, 300, 74, 16, !strcmp(g_co.mode, "locked"));
    gfx_round_rect(g, 22, 655, 32, 32, 8, RGB(16, 185, 129), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 12, 38, 671, "5G", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 64, 662, "智能择优锁小区", th->txt_main, 255, ALIGN_LEFT);
    {
        char csub[80], cfit[80];
        if (!strcmp(g_co.mode, "locked") && g_co.locked_pci > 0)
            snprintf(csub, sizeof(csub), "已锁 PCI %d · %sM · %s",
                     g_co.locked_pci, g_co.rec_dl[0] ? g_co.rec_dl : "--", g_co.city[0] ? g_co.city : "");
        else if (g_co.optimizing)
            snprintf(csub, sizeof(csub), "正在后台寻优测速中...");
        else
            snprintf(csub, sizeof(csub), "按位置测速推荐 · 移动自动解锁");
        utf8_fit_px(cfit, sizeof(cfit), csub, FONT_UI, 12, 220);
        gfx_text_vcenter(g, FONT_UI, 12, 64, 684, cfit,
                         !strcmp(g_co.mode, "locked") ? RGB(74, 222, 128) : th->txt_sub, 240, ALIGN_LEFT);
    }
    gfx_chevron_right(g, 293.0f, 671.0f, 3.6f, th->txt_muted, 210);
    gfx_hit_add(g, 10, 634, 300, 74, ACT_OPEN_SUB, SUB_CELLOPT);

    /* Card 8: Carrier Balance, Voice & Data Quota (y=716, h=74) */
    usage_load_state(0);
    gfx_glass_card(g, 10, 716, 300, 74, 16, g_usg.ok);
    gfx_round_rect(g, 22, 737, 32, 32, 8, RGB(236, 72, 153), 225, RGB(255, 255, 255), 40);
    gfx_text_vcenter(g, FONT_UI, 15, 38, 753, "¥", RGB(255, 255, 255), 255, ALIGN_CENTER);
    gfx_text_vcenter(g, FONT_UI, 14, 64, 744, "话费与套餐余量", th->txt_main, 255, ALIGN_LEFT);
    {
        char usub[80], ufit[80];
        if (g_usg.ok && (g_usg.fee_bal[0] || g_usg.gen_rem[0]))
            snprintf(usub, sizeof(usub), "余¥%s · 流量%s · 语音%s分",
                     g_usg.fee_bal[0] ? g_usg.fee_bal : "--",
                     g_usg.gen_rem[0] ? g_usg.gen_rem : "--",
                     g_usg.voice_rem[0] ? g_usg.voice_rem : "--");
        else if (g_usg.querying)
            snprintf(usub, sizeof(usub), "正在查询话费与余量...");
        else
            snprintf(usub, sizeof(usub), "免费短信查话费、语音与流量 ›");
        utf8_fit_px(ufit, sizeof(ufit), usub, FONT_UI, 12, 220);
        gfx_text_vcenter(g, FONT_UI, 12, 64, 766, ufit,
                         g_usg.ok ? RGB(244, 114, 182) : th->txt_sub, 240, ALIGN_LEFT);
    }
    gfx_chevron_right(g, 293.0f, 753.0f, 3.6f, th->txt_muted, 210);
    gfx_hit_add(g, 10, 716, 300, 74, ACT_OPEN_SUB, SUB_USAGE);
    return 798;""", 1)

# 6c3. Auto-refresh Weather, CellOpt & Usage when opening their subpages
open_sub_anchor = "        if (param == SUB_SMS || param == SUB_TOOLS) state_request_sms_refresh();"
assert open_sub_anchor in s, "missing ACT_OPEN_SUB anchor"
s = s.replace(open_sub_anchor, open_sub_anchor + """
        if (param == SUB_WEATHER) { g_wx_pick_city = 0; if (!g_wx.ok) wx_ctl_async("refresh", NULL); }
        if (param == SUB_CELLOPT) { g_co_loaded_at = 0; cellopt_ctl_async("refresh-ui", NULL); }
        if (param == SUB_USAGE) { g_usg_loaded_at = 0; usage_ctl_async("refresh-ui"); }""", 1)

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
                    if (!wake_call && !nv.stk_open && access("/tmp/.u60-usage-querying", F_OK) != 0) {
                        nv.sms_popup_open = 1;
                        nv.sms_popup_until = ms_deadline(now, 22000);
                    }
                }""", 1)

# 7b. Clear stale SMS popup when entering sleep so manual wake never shows old SMS
sleep_anchor = "    nv->pwr_sheet = 0;\n    nv->qr_modal = 0;"
assert sleep_anchor in s, "missing enter_sleep_screen anchor"
s = s.replace(sleep_anchor, "    nv->pwr_sheet = 0;\n    nv->qr_modal = 0;\n    nv->sms_popup_open = 0;\n    g_sms_reply_open = 0;\n    g_sms_reply_sending = 0;", 1)

# 7c. Ensure static Alpine musl binary honors OpenWrt /etc/TZ when TZ env is unset
main_anchor = "int main(int argc, char **argv)\n{\n"
assert main_anchor in s, "missing main() anchor"
s = s.replace(main_anchor, main_anchor + """    if (!getenv("TZ") || !*getenv("TZ")) {
        char tzbuf[64] = "CST-8";
        FILE *ftz = fopen("/etc/TZ", "r");
        if (ftz) {
            if (fgets(tzbuf, sizeof(tzbuf), ftz)) {
                size_t l = strlen(tzbuf);
                while (l > 0 && (tzbuf[l - 1] == '\\n' || tzbuf[l - 1] == '\\r' || tzbuf[l - 1] == ' '))
                    tzbuf[--l] = '\\0';
            }
            fclose(ftz);
        }
        if (tzbuf[0]) { setenv("TZ", tzbuf, 1); tzset(); }
    }
""", 1)

# 8. Poll STK Unix socket in main loop + wake screen on incoming STK prompt + auto-expire SMS popup
poll_anchor_v2 = "        struct pollfd pfds[7];\n        int nfds = 0, idx_t = -1, idx_wp = -1, idx_wms = -1, idx_uev = -1, idx_pmg = -1, idx_lan = -1;"
poll_anchor_v1 = "        struct pollfd pfds[6];\n        int nfds = 0, idx_t = -1, idx_wp = -1, idx_wms = -1, idx_uev = -1, idx_pmg = -1;"
if poll_anchor_v2 in s:
    poll_anchor = poll_anchor_v2
    poll_decl = (
        "        struct pollfd pfds[8];\n"
        "        int nfds = 0, idx_t = -1, idx_wp = -1, idx_wms = -1, idx_uev = -1, idx_pmg = -1, idx_lan = -1, idx_stk = -1;"
    )
elif poll_anchor_v1 in s:
    poll_anchor = poll_anchor_v1
    poll_decl = (
        "        struct pollfd pfds[7];\n"
        "        int nfds = 0, idx_t = -1, idx_wp = -1, idx_wms = -1, idx_uev = -1, idx_pmg = -1, idx_stk = -1;"
    )
else:
    raise AssertionError("missing pollfd anchor")
s = s.replace(poll_anchor, """        stk_try_connect();
        int stk_ev = stk_poll_read(&nv, now);
        if (stk_ev == 2) {
            passive_wake = 0;
            if (!screen_on) {
                wake_screen_now(&g, &disp, &nv, &st, &screen_on, &last_input_ms, now, 0, 0);
            } else {
                last_input_ms = now;
            }
            dirty = 1;
        } else if (stk_ev == 1) {
            dirty = 1;
        }
        if (nv.stk_open && !ms_before(now, nv.stk_deadline)) {
            nv.stk_open = 0;
            memset(nv.stk_pin, 0, sizeof(nv.stk_pin));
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
        if (g_sms_reply_sending && access("/tmp/u60-sms-send.res", F_OK) == 0) {
            char rbuf[256] = "";
            FILE *rfp = fopen("/tmp/u60-sms-send.res", "r");
            if (rfp) {
                size_t rn = fread(rbuf, 1, sizeof(rbuf) - 1, rfp);
                rbuf[rn] = '\\0';
                fclose(rfp);
            }
            unlink("/tmp/u60-sms-send.res");
            g_sms_reply_sending = 0;
            if (strstr(rbuf, "\\"ok\\":true") || strstr(rbuf, "\\"ok\\": true")) {
                g_sms_reply_open = 0;
                g_sms_reply_buf[0] = '\\0';
                g_sms_refresh_at = ms_deadline(now, 1800);
                show_toast(&nv, "短信已发送", now);
            } else {
                show_toast(&nv, "短信发送失败，请重试", now);
            }
            dirty = 1;
        }

""" + poll_decl + """
        if (g_stk_fd >= 0) { idx_stk = nfds; pfds[nfds].fd = g_stk_fd; pfds[nfds].events = POLLIN; nfds++; }""", 1)

after_poll_anchor = "        if (pr > 0 && idx_wp >= 0 && (pfds[idx_wp].revents & POLLIN)) {"
assert after_poll_anchor in s, "missing after_poll anchor"
s = s.replace(after_poll_anchor, """        if (pr > 0 && idx_stk >= 0 && (pfds[idx_stk].revents & (POLLIN | POLLHUP | POLLERR))) {
            int se = stk_poll_read(&nv, now);
            if (se == 2) {
                passive_wake = 0;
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

# 7d. Keep screen awake while an STK modal is open & never sleep forever with disconnected g_stk_fd
stk_keep_anchor = "            if (call_ui_live) {\n                last_input_ms = now;"
assert stk_keep_anchor in s, "missing call_ui_live anchor"
s = s.replace(stk_keep_anchor, "            if (nv.stk_open) {\n                last_input_ms = now;\n                passive_wake = 0;\n            }\n" + stk_keep_anchor, 1)

sleep_to_anchor = "        int timeout_ms = !screen_on ? -1 :"
assert sleep_to_anchor in s, "missing sleep timeout_ms anchor"
s = s.replace(sleep_to_anchor, "        int timeout_ms = !screen_on ? (g_stk_fd < 0 ? 2000 : -1) :", 1)

p.write_text(s, "utf-8")
print("Successfully patched", p)
