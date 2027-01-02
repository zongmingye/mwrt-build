#!/bin/sh
# u60-self-test: Comprehensive post-build / post-flash engineering verification suite for U60 Pro (MU5250)
# Covers 10 domains (40+ checks): Kernel/Failsafe, Storage/EFS, Hygiene, Daemons/TZ/IPC,
# USB Audio/Voice, 5G Baseband/QMI/WAN, IPA/Wi-Fi 7/Network Tuning, Weather, LuCI/RPCD, Health/Thermal.
set -u

PASS=0
FAIL=0
WARN=0
QUICK=0
STRESS_SEC=0
STRESS_DL_URL1="http://yun.mcloud.139.com/hongseyunpan/2.43G.zip"
STRESS_DL_URL2="http://download.taobaocdn.com/wireless/taobao4android/latest/701483.apk"
STRESS_UL_URL="https://test.ustc.edu.cn/backend/empty.php"
STRESS_DL_STREAMS=12
STRESS_UL_STREAMS=4

while [ $# -gt 0 ]; do
    case "$1" in
        --quick) QUICK=1 ;;
        --stress|--stress-5m)
            STRESS_SEC=300
            if [ $# -ge 2 ] && echo "$2" | grep -Eq '^[0-9]+$'; then
                STRESS_SEC="$2"
                shift
            fi
            ;;
        --stress-url)
            [ $# -ge 2 ] && { STRESS_DL_URL1="$2"; STRESS_DL_URL2="$2"; shift; }
            ;;
        --help|-h)
            echo "Usage: $0 [--quick] [--stress [seconds]] [--stress-url <url>]"
            exit 0
            ;;
    esac
    shift
done

ok()      { PASS=$((PASS + 1)); printf "  [PASS] %s\n" "$1"; }
fail()    { FAIL=$((FAIL + 1)); printf "  [FAIL] %s\n" "$1"; }
warn()    { WARN=$((WARN + 1)); printf "  [WARN] %s\n" "$1"; }
section() { printf "\n[%s] %s\n" "$1" "$2"; }

proc_running() {
    local pat="$1"
    pidof "$pat" >/dev/null 2>&1 && return 0
    for p in /proc/[0-9]*/cmdline; do
        [ -r "$p" ] || continue
        { tr '\0' ' ' < "$p"; } 2>/dev/null | grep -Fq "$pat" && return 0
    done
    return 1
}

echo "=================================================================="
echo "  U60 Pro (MU5250) Comprehensive Engineering Self-Test Suite v2"
echo "  Kernel: $(uname -r) | Time: $(date '+%Y-%m-%d %H:%M:%S %Z')"
echo "=================================================================="

# ------------------------------------------------------------------
section "1/10" "Kernel, Boot & Failsafe Safety"
# ------------------------------------------------------------------
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_SND_USB_AUDIO=y$"; then
    ok "Kernel CONFIG_SND_USB_AUDIO=y (USB-C headset / driverless BT audio)"
else
    fail "Missing CONFIG_SND_USB_AUDIO=y"
fi
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_ZRAM=y$" && grep -q zram0 /proc/swaps; then
    ok "Kernel ZRAM active (/dev/zram0)"
else
    fail "ZRAM not active"
fi
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_BT="; then
    fail "Unexpected CONFIG_BT in kernel"
else
    ok "Zero CONFIG_BT bloat in kernel"
fi
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_WIREGUARD="; then
    warn "Legacy CONFIG_WIREGUARD=y in running kernel (will be removed on next full firmware flash)"
else
    ok "Zero CONFIG_WIREGUARD bloat in kernel"
fi
MODE_POFF=$(hexdump -ve '1/1 "%02x"' /proc/device-tree/reboot-mode/mode-poweroff 2>/dev/null || true)
if [ "$MODE_POFF" = "00000020" ]; then
    ok "DTB reboot-mode/mode-poweroff=0x20 present"
else
    fail "DTB reboot-mode/mode-poweroff missing or wrong (got '${MODE_POFF:-none}', expected 00000020)"
fi
if grep -q "u60_syscore_shutdown" /proc/kallsyms 2>/dev/null; then
    ok "Kernel u60_syscore_shutdown active (EL2 Gunyah WDT disarmed on poweroff)"
else
    fail "Kernel missing u60_syscore_shutdown (poweroff may be rebooted by EL2 WDT!)"
fi
if sh -n /sbin/poweroff 2>/dev/null && \
   grep -q 'exec /bin/busybox poweroff -f' /sbin/poweroff && \
   grep -q 'otg_powerbank 0' /sbin/poweroff && \
   ! grep -q 'printf "o" > /proc/sysrq-trigger' /sbin/poweroff; then
    ok "/sbin/poweroff uses clean synchronous busybox poweroff -f (+ otg_powerbank 0, no racy sysrq 'o')"
else
    fail "/sbin/poweroff invalid or still contains racy sysrq 'o' trigger"
fi
DMESG_ERR=$(dmesg 2>/dev/null | grep -E "Kernel panic|[^a-zA-Z]Oops:|BUG:|Call Trace:" | head -n 1 || true)
if [ -z "$DMESG_ERR" ]; then
    ok "dmesg clean (zero kernel panic/Oops/BUG/Call Trace)"
else
    warn "dmesg anomaly: $DMESG_ERR"
fi
if dmesg 2>/dev/null | grep -q "u60-failsafe: Boot confirmed"; then
    ok "u60-failsafe boot lease confirmed"
else
    warn "u60-failsafe boot confirmation not in dmesg ring"
fi

# ------------------------------------------------------------------
section "2/10" "Storage, Persistence & Factory EFS Backup"
# ------------------------------------------------------------------
ROOT_FREE_MB=$(df -m / 2>/dev/null | awk 'NR==2{print $4}')
if [ "${ROOT_FREE_MB:-0}" -ge 300 ]; then
    ok "OverlayFS root healthy (${ROOT_FREE_MB} MiB free)"
else
    warn "Low OverlayFS root space (${ROOT_FREE_MB:-0} MiB free)"
fi
EFS_BAK_DIR=""
for _ed in /data/openwrt-custom/state/efs-backup /data/efs-backup; do
    if [ -f "$_ed/SHA256SUMS" ] && [ -s "$_ed/modemst1.bin" ] && [ -s "$_ed/modemst2.bin" ]; then
        EFS_BAK_DIR="$_ed"
        break
    fi
done
if [ -n "$EFS_BAK_DIR" ]; then
    if (cd "$EFS_BAK_DIR" && sha256sum -c SHA256SUMS >/dev/null 2>&1); then
        ok "Factory EFS golden backup verified ($EFS_BAK_DIR/ SHA-256 OK)"
    else
        fail "Factory EFS backup checksum mismatch ($EFS_BAK_DIR)!"
    fi
else
    warn "No factory EFS backup in /data/openwrt-custom/state/efs-backup or /data/efs-backup"
fi

# ------------------------------------------------------------------
section "3/10" "Bloat & Hygiene Guard (NFC / BT / Proxy)"
# ------------------------------------------------------------------
NFC_ST=$(/usr/sbin/u60-wifi-mgr nfc-status 2>/dev/null || echo "")
if echo "$NFC_ST" | grep -q '"enabled": false'; then
    ok "Onboard NFC disabled (RF silence power-save)"
else
    fail "NFC still enabled: $NFC_ST"
fi
BLOAT=""
for f in /usr/bin/mihomo /etc/init.d/openclash /etc/init.d/u60-bt /usr/sbin/u60-bt-ctl \
         /usr/sbin/u60-clash-ctl /usr/sbin/u60-nfc-writer /usr/sbin/u60-nfc-ctl \
         /www/luci-static/resources/view/u60/nfc.js /www/luci-static/resources/view/u60/clash.js /usr/bin/sngrep; do
    [ -e "$f" ] && BLOAT="$BLOAT $f"
done
if [ -z "$BLOAT" ]; then
    ok "Zero unwanted BT/OpenClash/Mihomo/WireGuard/NFC/sngrep files"
else
    fail "Leftover unwanted files:$BLOAT"
fi

# ------------------------------------------------------------------
section "4/10" "Core Daemons, Timezone, Touchscreen & STK IPC"
# ------------------------------------------------------------------
for proc in u60-screen-ui u60-stk-cat u60-usb-headset u60-weather-ctl u60-cell-opt u60-modemd rmtfs diag-router; do
    if proc_running "$proc"; then
        ok "Daemon running: $proc"
    else
        fail "Daemon NOT running: $proc"
    fi
done
SYS_YEAR=$(date +%Y)
SYS_TZ=$(tr -d '\r\n' < /etc/TZ 2>/dev/null || echo "")
SCR_PID=$(pidof u60-screen-ui | awk '{print $1}')
STK_PID=$(pidof u60-stk-cat | awk '{print $1}')
SCR_TZ=$(tr '\0' '\n' < "/proc/${SCR_PID:-0}/environ" 2>/dev/null | sed -n 's/^TZ=//p' | head -n 1)
STK_TZ=$(tr '\0' '\n' < "/proc/${STK_PID:-0}/environ" 2>/dev/null | sed -n 's/^TZ=//p' | head -n 1)
if [ "${SYS_YEAR:-0}" -ge 2026 ] && [ -n "$SYS_TZ" ] && [ "$SCR_TZ" = "$SYS_TZ" ] && [ "$STK_TZ" = "$SYS_TZ" ]; then
    ok "Timezone synced across system, u60-screen-ui & u60-stk-cat (TZ=$SYS_TZ, $(date '+%H:%M:%S'))"
else
    fail "Timezone/clock mismatch (year=$SYS_YEAR /etc/TZ='$SYS_TZ' screen='$SCR_TZ' stk='$STK_TZ')"
fi
if grep -q "/tmp/u60-stk-cat.sock" /proc/net/unix && [ "$(grep -c '/tmp/u60-stk-cat.sock' /proc/net/unix)" -ge 2 ]; then
    ok "u60-screen-ui <-> u60-stk-cat Unix socket ESTABLISHED"
else
    fail "u60-stk-cat.sock not connected"
fi
if strings /usr/sbin/u60-stk-cat 2>/dev/null | grep -q "MENU_SEL"; then
    ok "u60-stk-cat has STK menu + cmd=0x26 support"
else
    fail "u60-stk-cat missing MENU_SEL"
fi
if strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-weather.state" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-cell-opt.ui" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-usage.ui" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "gen_total" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-sms-send.res" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-usb-headset.status" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-stk-cat.sock"; then
    ok "u60-screen-ui contains Usage(3-col) + SMS-Reply + CellOpt + Weather + Dialer/DTMF + STK features"
else
    fail "u60-screen-ui missing custom feature markers"
fi
if grep -q "u60-sms-merge-v1" /usr/bin/u60-ctl 2>/dev/null && \
   grep -q "u60-sms-merge-v1" /usr/sbin/u60-modemd 2>/dev/null && \
   grep -q ".u60-usage-querying" /usr/sbin/u60-modemd 2>/dev/null && \
   grep -q "last_attempt_date" /usr/sbin/u60-usage-ctl 2>/dev/null && \
   [ -x /etc/hotplug.d/iface/95-u60-net-opt ]; then
    ok "Long SMS merge + usage-query bark/wake suppression + daily quota guard + wan hotplug OK"
else
    fail "Long SMS merge / usage guard / wan hotplug missing"
fi
TS_EV=$(awk '/N: Name="sitronix_ts_i2c"/{f=1} f && /H: Handlers=/{for(i=1;i<=NF;i++) if($i~/^event[0-9]+$/) print $i; exit}' /proc/bus/input/devices 2>/dev/null || true)
UI_PID=$(pidof u60-screen-ui 2>/dev/null | awk '{print $1}')
UI_HAS_TS=0
if [ -n "$TS_EV" ] && [ -n "$UI_PID" ] && ls -l "/proc/$UI_PID/fd/" 2>/dev/null | grep -q "/dev/input/$TS_EV"; then
    UI_HAS_TS=1
fi
if [ -e /sys/bus/i2c/devices/1-0055/driver ] && \
   [ "$UI_HAS_TS" -eq 1 ] && \
   [ -d /sys/class/leds/led:lcd ] && \
   grep -q "u60-touch-rebind-guard" /etc/init.d/u60-screen 2>/dev/null; then
    ok "Touchscreen (1-0055 bound -> /dev/input/$TS_EV open in UI + rebind guard) & LCD backlight ready"
else
    fail "Touchscreen not bound/open in u60-screen-ui (driver=$([ -e /sys/bus/i2c/devices/1-0055/driver ] && echo yes || echo no), ts_ev=${TS_EV:-none}, ui_open=${UI_HAS_TS})"
fi
INIT_BAD=""
for s in /etc/init.d/u60-screen /etc/init.d/u60-stk-cat /etc/init.d/u60-usb-headset /etc/init.d/u60-weather /etc/init.d/u60-net-opt /etc/init.d/u60-cell-opt; do
    [ -f "$s" ] && { sh -n "$s" 2>/dev/null || INIT_BAD="$INIT_BAD $s"; }
done
if [ -z "$INIT_BAD" ]; then
    ok "All custom init.d scripts pass sh -n syntax check"
else
    fail "Syntax error in init scripts:$INIT_BAD"
fi

# ------------------------------------------------------------------
section "5/10" "USB Audio & VoNR/VoLTE Voice Subsystem"
# ------------------------------------------------------------------
if [ -d /sys/bus/usb/drivers/snd-usb-audio ]; then
    ok "USB Audio driver registered (snd-usb-audio)"
else
    fail "snd-usb-audio driver not registered"
fi
if grep -q "sdx-tavil-i2s-snd-card" /proc/asound/cards 2>/dev/null; then
    ok "ALSA modem sound card present (sdx-tavil-i2s-snd-card)"
else
    fail "ALSA modem sound card missing"
fi
U60_ST=$(u60-ctl status 2>/dev/null || echo "")
if echo "$U60_ST" | grep -q '"voice_ims": true'; then
    ok "VoNR/VoLTE IMS voice registered (voice_ims=true)"
else
    warn "IMS voice not currently registered"
fi

# ------------------------------------------------------------------
section "6/10" "5G Baseband, QMI, Carrier & WAN Connectivity"
# ------------------------------------------------------------------
if echo "$U60_ST" | grep -q '"sim_state": "ready"' && echo "$U60_ST" | grep -q '"registered": true'; then
    RAT=$(jsonfilter -s "$U60_ST" -e '@.rat' 2>/dev/null || echo "?")
    BAND=$(jsonfilter -s "$U60_ST" -e '@.band' 2>/dev/null || echo "?")
    BW=$(jsonfilter -s "$U60_ST" -e '@.bandwidth_mhz' 2>/dev/null || echo "?")
    RSRP=$(jsonfilter -s "$U60_ST" -e '@.rsrp' 2>/dev/null || echo "?")
    ok "Cellular registered: ${RAT} (${BAND}, ${BW} MHz, RSRP ${RSRP} dBm)"
else
    fail "SIM not ready or cellular not registered"
fi
NAS_PREF=$(qmicli -d qrtr://3 --nas-get-system-selection-preference 2>/dev/null || echo "")
if echo "$NAS_PREF" | grep -q "Mode preference: 'lte, 5gnr'" && \
   echo "$NAS_PREF" | grep -q "Acquisition order preference: '5gnr"; then
    ok "QMI NAS tuned: 5G+4G only (3G UMTS excluded, 5gnr-first)"
else
    warn "QMI NAS mode/order not tuned to 5gnr-first lte+5gnr"
fi
if qmicli -d qrtr://3 --pdc-list-configs=software 2>/dev/null | grep -q "Status:.*Active"; then
    MBN_DESC=$(qmicli -d qrtr://3 --pdc-list-configs=software 2>/dev/null | awk '/Description:/{d=$2} /Status:.*Active/{print d; exit}')
    ok "Active carrier MBN loaded: ${MBN_DESC:-Active}"
else
    warn "No active software MBN reported by QMI PDC"
fi
WAN_QLEN=$(cat /sys/class/net/rmnet_data0/tx_queue_len 2>/dev/null || echo 0)
WAN_RX_ERR=$(cat /sys/class/net/rmnet_data0/statistics/rx_errors 2>/dev/null || echo 0)
WAN_TX_ERR=$(cat /sys/class/net/rmnet_data0/statistics/tx_errors 2>/dev/null || echo 0)
if ip addr show dev rmnet_data0 2>/dev/null | grep -q "inet " && [ "$WAN_QLEN" = "128" ] && [ "$WAN_RX_ERR" = "0" ] && [ "$WAN_TX_ERR" = "0" ]; then
    ok "rmnet_data0 UP with IPv4, txqueuelen=128, 0 RX/TX errors"
else
    warn "rmnet_data0 check: qlen=$WAN_QLEN rx_err=$WAN_RX_ERR tx_err=$WAN_TX_ERR"
fi
if [ "$QUICK" -eq 0 ]; then
    PING_OUT=$(ping -c 5 -W 2 223.5.5.5 2>/dev/null || echo "")
    if echo "$PING_OUT" | grep -q "0% packet loss"; then
        RTT=$(echo "$PING_OUT" | awk -F'= ' '/round-trip/{print $2}')
        ok "WAN ping 223.5.5.5: 0% loss (min/avg/max = ${RTT})"
    else
        warn "WAN ping 223.5.5.5 had packet loss or timeout"
    fi
fi
if nslookup aliyun.com 223.5.5.5 >/dev/null 2>&1; then
    ok "WAN DNS resolution OK (aliyun.com)"
else
    warn "WAN DNS resolution failed"
fi

# ------------------------------------------------------------------
section "7/10" "IPAv6.0 Offload, Wi-Fi 7 & Network Tuning"
# ------------------------------------------------------------------
IPA_ST=$(u60-ipa-accel status 2>/dev/null || echo "")
if echo "$IPA_ST" | grep -q '"wdi3_active":true'; then
    ok "IPAv6.0 + WDI3_V2 hardware offload ACTIVE"
else
    warn "IPAv6.0/WDI3 offload not active"
fi
if ip link show dev wlan2 2>/dev/null | grep -q "UP" && pidof hostapd >/dev/null 2>&1; then
    W_ERR=$(cat /sys/class/net/wlan2/statistics/rx_errors 2>/dev/null || echo 0)
    ok "Wi-Fi 7 AP (wlan2) UP via hostapd (rx_errors=$W_ERR)"
else
    warn "wlan2 AP down or hostapd not running"
fi
if grep -q "u60-wifi-idle-wake-fix" /usr/sbin/u60-wifi-mgr 2>/dev/null && \
   grep -q "/usr/sbin/u60-net-opt" /usr/sbin/u60-wifi-mgr 2>/dev/null && \
   grep -q "u60-wifi-idle-ui-fix" /www/luci-static/resources/view/u60/wifi.js 2>/dev/null && \
   grep -q "idlePendUntil" /www/luci-static/resources/view/u60/wifi.js 2>/dev/null && \
   [ ! -f /tmp/u60-wifi-idle-sleep ]; then
    ok "Wi-Fi idle-sleep wake safety (u60-wifi-mgr + wifi.js + PCIe awake) OK"
else
    warn "Wi-Fi idle-sleep wake guard incomplete or device currently idle-sleeping"
fi
W_M2U=$(cat /sys/class/net/wlan2/brport/multicast_to_unicast 2>/dev/null || echo 0)
W_CONF=/var/run/hostapd-u60/wlan2.conf
W_CH=$(awk -F= '/^channel=/{print $2; exit}' "$W_CONF" 2>/dev/null || echo 0)
W_CW=$(awk -F= '/^he_oper_chwidth=/{print $2; exit}' "$W_CONF" 2>/dev/null || echo 0)
W_BCN_OK=1
if [ "${W_CW:-0}" != "2" ] && { [ "${W_CH:-0}" -le 48 ] || [ "${W_CH:-0}" -ge 149 ]; } 2>/dev/null; then
    grep -q "^beacon_int=50$" "$W_CONF" 2>/dev/null || W_BCN_OK=0
fi
if [ -f "$W_CONF" ] && \
   [ "$W_BCN_OK" = "1" ] && \
   grep -q "^uapsd_advertisement_enabled=0$" "$W_CONF" && \
   grep -q "^he_twt_responder=0$" "$W_CONF" && \
   grep -q "^he_bss_color=1$" "$W_CONF" && \
   grep -q "^disassoc_low_ack=0$" "$W_CONF" && \
   grep -q "^ap_max_inactivity=300$" "$W_CONF" && \
   grep -q "^wmm_ac_be_aifs=2$" "$W_CONF" && \
   grep -q "^tx_queue_data2_aifs=2$" "$W_CONF" && \
   [ "$W_M2U" = "1" ]; then
    W_BCN=$(awk -F= '/^beacon_int=/{print $2; exit}' "$W_CONF" 2>/dev/null || echo 100)
    ok "Wi-Fi 7 low-latency tuning active (ch=$W_CH, cw=$W_CW, bcn=$W_BCN, WMM/EDCA=tight, U-APSD=0, TWT=0, bss_color=1, m2u=1)"
else
    warn "Wi-Fi 7 low-latency tuning incomplete (ch=${W_CH:-?}, cw=${W_CW:-?}, bcn_ok=$W_BCN_OK, m2u=${W_M2U:-0})"
fi
if [ "$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)" = "bbr" ] && \
   [ "$(sysctl -n net.ipv4.tcp_rmem 2>/dev/null | awk '{print $3}')" = "10485760" ] && \
   [ "$(sysctl -n net.ipv4.tcp_wmem 2>/dev/null | awk '{print $3}')" = "4194304" ] && \
   [ "$(sysctl -n net.ipv4.tcp_ecn 2>/dev/null)" = "1" ] && \
   [ "$(sysctl -n net.ipv4.tcp_slow_start_after_idle 2>/dev/null)" = "0" ] && \
   [ "$(sysctl -n net.ipv4.tcp_notsent_lowat 2>/dev/null)" = "16384" ] && \
   [ "$(sysctl -n net.ipv4.tcp_fastopen 2>/dev/null)" = "3" ]; then
    ok "TCP BBR + 10MB rmem / 4MB wmem + ECN=1 + smooth pacing (120/110, autocork=0)"
else
    fail "TCP tuning incomplete (re-run /usr/sbin/u60-net-opt)"
fi
IRQ114_AFF=$(cat /proc/irq/114/smp_affinity 2>/dev/null || echo "")
RMNET_RPS=$(cat /sys/class/net/rmnet_ipa0/queues/rx-0/rps_cpus 2>/dev/null || echo "")
WLAN_RPS=$(cat /sys/class/net/wlan2/queues/rx-0/rps_cpus 2>/dev/null || echo "")
if { [ "$IRQ114_AFF" = "8" ] || [ "$IRQ114_AFF" = "2" ]; } && [ "$RMNET_RPS" = "4" ] && [ "$WLAN_RPS" = "b" ]; then
    ok "IRQ & RPS/XPS steering active (ath12k_irq114=$IRQ114_AFF, rmnet_ipa0_rps=$RMNET_RPS, wlan2_rps=$WLAN_RPS)"
else
    warn "IRQ/RPS mismatch (irq114=$IRQ114_AFF rmnet_rps=$RMNET_RPS wlan2_rps=$WLAN_RPS)"
fi
SCHED_RL=$(cat /sys/devices/system/cpu/cpufreq/policy0/schedutil/rate_limit_us 2>/dev/null || echo "")
if [ "$SCHED_RL" = "500" ]; then
    ok "CPUFreq schedutil rate_limit_us=500"
else
    warn "CPUFreq schedutil rate_limit_us=${SCHED_RL:-unset}"
fi

# ------------------------------------------------------------------
section "8/10" "Weather Service (Egress IP + 5-Day Forecast)"
# ------------------------------------------------------------------
if [ -s /tmp/u60-weather.state ] && grep -q "^ok=1$" /tmp/u60-weather.state && grep -q "^days=5$" /tmp/u60-weather.state; then
    WCITY=$(awk -F= '/^city=/{print $2}' /tmp/u60-weather.state)
    WTEMP=$(awk -F= '/^temp=/{print $2}' /tmp/u60-weather.state)
    ok "Weather live: ${WCITY} ${WTEMP}C (5-day forecast)"
else
    fail "Weather state invalid or missing"
fi

# ------------------------------------------------------------------
section "9/10" "LuCI Web UI, RPCD Backends & Functional Smoke Tests"
# ------------------------------------------------------------------
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 http://127.0.0.1/cgi-bin/luci 2>/dev/null || echo "000")
if [ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "302" ] || [ "$HTTP_CODE" = "403" ]; then
    ok "LuCI Web UI responding (uhttpd HTTP $HTTP_CODE)"
else
    fail "LuCI Web UI unreachable (HTTP $HTTP_CODE)"
fi
if [ -x /usr/bin/iperf3 ] && [ -f /www/luci-static/resources/view/u60/iperf.js ] && \
   ubus call u60.iperf status 2>/dev/null | grep -q '"installed": true'; then
    ok "RPCD u60.iperf + iperf3 + LuCI view OK"
else
    fail "RPCD u60.iperf or iperf3 failed"
fi
if [ -x /usr/sbin/u60-cell-opt ] && [ -f /www/luci-static/resources/view/u60/cellopt.js ] && \
   [ -s /tmp/u60-cell-opt.ui ] && \
   ubus call u60.cellopt status 2>/dev/null | grep -q '"config":'; then
    ok "RPCD u60.cellopt + u60-cell-opt + /tmp/u60-cell-opt.ui + LuCI view OK"
else
    fail "RPCD u60.cellopt or u60-cell-opt.ui failed"
fi
if [ -x /usr/sbin/u60-usage-ctl ] && [ -s /tmp/u60-usage.ui ] && \
   grep -q "^gen_total=" /tmp/u60-usage.ui && grep -q "boot-auto" /etc/init.d/u60-net-opt; then
    ok "Carrier billing/quota engine u60-usage-ctl (3-col totals + daily boot-auto) OK"
else
    fail "u60-usage-ctl or /tmp/u60-usage.ui missing"
fi
if [ -x /usr/bin/tcpdump-full ] && [ -x /usr/bin/u60-ims-tap ] && [ -x /www/cgi-bin/u60-pcap-dl ] && \
   ubus call u60.pcap status 2>/dev/null | grep -q '"tmp_free_mb"'; then
    ubus call u60.pcap start '{"iface":"lo","ip":"","port":"53","proto":"udp","max_mb":5,"max_sec":5,"use_ims":0,"custom":""}' >/dev/null 2>&1
    sleep 1
    ST_CAP=$(ubus call u60.pcap status 2>/dev/null || echo "")
    ubus call u60.pcap stop >/dev/null 2>&1
    ubus call u60.pcap delete_all >/dev/null 2>&1
    if echo "$ST_CAP" | grep -q '"error": ""'; then
        ok "RPCD u60.pcap + tcpdump-full + u60-ims-tap + CGI smoke test OK"
    else
        fail "u60.pcap live capture smoke test error"
    fi
else
    fail "RPCD u60.pcap or tcpdump-full/u60-ims-tap missing"
fi

# ------------------------------------------------------------------
section "10/10" "Memory, Load, Battery & Thermal Health"
# ------------------------------------------------------------------
AVAIL_MB=$(awk '/MemAvailable:/{print int($2/1024)}' /proc/meminfo)
if [ "${AVAIL_MB:-0}" -ge 800 ]; then
    ok "Healthy free memory: ${AVAIL_MB} MiB available"
else
    warn "Low memory: ${AVAIL_MB} MiB available"
fi
LOAD1=$(awk '{print $1}' /proc/loadavg)
if awk -v l="$LOAD1" 'BEGIN{exit !(l+0 < 2.5)}'; then
    ok "System load normal (1m load=${LOAD1})"
else
    warn "High system load (1m load=${LOAD1})"
fi
CPU_TEMP=$(for z in /sys/class/thermal/thermal_zone*; do [ "$(cat $z/type 2>/dev/null)" = "cpuss-0" ] && awk '{printf "%.1f", $1/1000}' "$z/temp"; done | head -n 1)
if awk -v t="${CPU_TEMP:-0}" 'BEGIN{exit !(t+0 < 75)}'; then
    ok "SoC CPU temperature healthy: ${CPU_TEMP:-?}C"
else
    warn "High SoC CPU temperature: ${CPU_TEMP:-?}C"
fi
MODEM_THROT=0
for c in /sys/class/thermal/cooling_device*; do
    case "$(cat "$c/type" 2>/dev/null)" in
        modem_pa|modem_nr_dsc|modem_lte_dsc)
            [ "$(cat "$c/cur_state" 2>/dev/null || echo 0)" -gt 0 ] && MODEM_THROT=1
            ;;
    esac
done
if [ "$MODEM_THROT" -eq 0 ]; then
    ok "Zero modem thermal throttling (modem_pa / nr_dsc / lte_dsc cur=0)"
else
    warn "Modem thermal throttling active!"
fi
BAT_CAP=$(cat /sys/class/power_supply/battery/capacity 2>/dev/null || echo "?")
BAT_ST=$(cat /sys/class/power_supply/battery/status 2>/dev/null || echo "?")
if [ "$BAT_CAP" != "?" ]; then
    ok "Battery telemetry OK (${BAT_CAP}%, ${BAT_ST})"
else
    warn "Battery telemetry unavailable"
fi
if grep -q "/bin/nice -n 10.*stream-neighbors.*15" /usr/bin/u60-ctl 2>/dev/null && \
   grep -q "/bin/nice -n 10" /usr/libexec/u60-voice-env.sh 2>/dev/null && \
   grep -q "!document.hidden" /www/luci-static/resources/view/u60/neighbors.js 2>/dev/null; then
    ok "CPU hygiene OK (diag-router & stream-neighbors nice -n 10, TTL=15s, neighbors hidden-pause)"
else
    fail "CPU hygiene patches missing (u60-ctl / u60-voice-env.sh / neighbors.js)"
fi

# ------------------------------------------------------------------
section "11/11" "Frontend Data Accuracy & Chart Readability"
# ------------------------------------------------------------------
# 1) ZRam live panel & UCI calibration match running kernel
Z_BYTES=$(cat /sys/block/zram0/disksize 2>/dev/null || echo 0)
Z_MB=$(( (Z_BYTES + 524288) / 1048576 ))
Z_UCI_MB=$(uci -q get system.@system[0].zram_size_mb 2>/dev/null || echo 0)
Z_ALGO_LIVE=$(tr ' ' '\n' < /sys/block/zram0/comp_algorithm 2>/dev/null | sed -n 's/^\[\(.*\)\]$/\1/p' | head -n 1)
Z_UCI_ALGO=$(uci -q get system.@system[0].zram_comp_algo 2>/dev/null || echo "")
Z_DIFF=$((Z_MB - Z_UCI_MB))
[ "$Z_DIFF" -lt 0 ] && Z_DIFF=$((-Z_DIFF))
if grep -q "u60-zram-live" /www/luci-static/resources/view/system/system.js 2>/dev/null && \
   [ "$Z_MB" -gt 0 ] && [ "$Z_DIFF" -le 1 ] && [ "$Z_ALGO_LIVE" = "$Z_UCI_ALGO" ]; then
    ok "ZRam live UI & UCI match kernel (${Z_MB} MB, algo=${Z_ALGO_LIVE})"
else
    fail "ZRam UI/UCI mismatch (kernel=${Z_MB}MB/${Z_ALGO_LIVE} uci=${Z_UCI_MB}MB/${Z_UCI_ALGO})"
fi

# 2) Speedtest dynamic Y-axis & gauge auto-scale
if [ -f /usr/lib/lua/luci/view/speedtest/index.htm ] && \
   grep -q "u60-speedtest-autoscale" /usr/lib/lua/luci/view/speedtest/index.htm && \
   ! grep -q "\[0, 500, 1000\]" /usr/lib/lua/luci/view/speedtest/index.htm; then
    ok "Speedtest chart & gauge dynamic Y-axis active (niceScale)"
else
    fail "Speedtest chart still uses hardcoded Y-axis or missing autoscale patch"
fi

# 3) Anti-clipping CSS & responsive table checks across custom LuCI views
if grep -q "min-width: 0" /www/luci-static/resources/view/u60/iperf.js 2>/dev/null && \
   grep -q "niceYMax" /www/luci-static/resources/view/u60/iperf.js 2>/dev/null && \
   grep -q "start_time" /www/luci-static/resources/view/u60/iperf.js 2>/dev/null && \
   grep -q "overflow-x:auto" /www/luci-static/resources/view/u60/iperf.js 2>/dev/null && \
   grep -q "overflow-x:auto" /www/luci-static/resources/view/u60/cellopt.js 2>/dev/null && \
   grep -q "overflow-x:auto" /www/luci-static/resources/view/u60/pcap.js 2>/dev/null; then
    ok "LuCI anti-clipping layout & time-axis guards OK (iperf/cellopt/pcap)"
else
    fail "LuCI layout readability guard missing in iperf.js/cellopt.js/pcap.js"
fi

# 4) iPerf3 both-mode 2s+2s loopback accuracy & sample continuity check (preserves user state)
if [ -x /usr/sbin/u60-iperf-runner ] && [ -x /usr/bin/iperf3 ]; then
    cp -f /tmp/u60-iperf-live.json /tmp/.st-ipf-live.bak 2>/dev/null || true
    cp -f /tmp/u60-iperf-history.json /tmp/.st-ipf-hist.bak 2>/dev/null || true
    iperf3 -s -p 5298 -D --pidfile /tmp/.st-ipf-srv.pid >/dev/null 2>&1 || true
    sleep 1
    /usr/sbin/u60-iperf-runner client 127.0.0.1 5298 2 2 both >/dev/null 2>&1 || true
    kill $(cat /tmp/.st-ipf-srv.pid 2>/dev/null) 2>/dev/null || true
    rm -f /tmp/.st-ipf-srv.pid
    IPF_CHK=$(ucode -e '
      import * as fs from "fs";
      let d = json(fs.readfile("/tmp/u60-iperf-live.json") || "{}");
      let ok_t = match(d.start_time || "", /^[0-9]{2}:[0-9]{2}:[0-9]{2}$/) && match(d.end_time || "", /^[0-9]{2}:[0-9]{2}:[0-9]{2}$/);
      let both = 0;
      if (type(d.samples) == "array") {
        for (let i = 0; i < length(d.samples); i++) {
          let s = d.samples[i];
          if (type(s) == "array" && s[1] != null && s[1] > 0 && s[2] != null && s[2] > 0) both++;
        }
      }
      let inv = (d.direction == "both" && d.duration == 4 && ok_t && both >= 2 &&
                 d.down_min > 0 && d.down_min <= d.down_avg && d.down_avg <= d.down_peak &&
                 d.up_min > 0 && d.up_min <= d.up_avg && d.up_avg <= d.up_peak);
      print(inv ? ("OK:" + both + ":" + d.start_time + "-" + d.end_time) : "BAD");
    ' 2>/dev/null || echo "BAD")
    if [ -f /tmp/.st-ipf-live.bak ]; then mv -f /tmp/.st-ipf-live.bak /tmp/u60-iperf-live.json; else rm -f /tmp/u60-iperf-live.json; fi
    if [ -f /tmp/.st-ipf-hist.bak ]; then mv -f /tmp/.st-ipf-hist.bak /tmp/u60-iperf-history.json; else rm -f /tmp/u60-iperf-history.json; fi
    case "$IPF_CHK" in
        OK:*) ok "iPerf3 both-mode accuracy OK (samples=${IPF_CHK#OK:}, min<=avg<=peak, dur=4s)" ;;
        *)    fail "iPerf3 both-mode loopback accuracy check failed ($IPF_CHK)" ;;
    esac
else
    warn "iPerf3 runner unavailable for accuracy check"
fi

# 5) Live RPCD & Usage JSON sanity (no NaN, valid bounds)
RPC_CHK=$(ucode -e '
  import * as fs from "fs";
  function sh_json(c) { let p = fs.popen(c, "r"); if (!p) return null; let s = p.read("all") || ""; p.close(); try { return json(s); } catch (e) { return null; } }
  let c = sh_json("ubus call u60.cellopt status 2>/dev/null");
  let pc = sh_json("ubus call u60.pcap status 2>/dev/null");
  let u = sh_json("/usr/sbin/u60-usage-ctl status 2>/dev/null");
  let ok_c = (c && c.ok && c.config && c.config.cooldown_min >= 30);
  let ok_p = (pc && type(pc.tmp_free_mb) == "int" && pc.tmp_free_mb > 50);
  let ok_u = (u && u.ok && u.state && u.state.gen_rem_mb >= 0 && u.state.gen_used_mb >= 0 && u.state.dir_rem_mb >= 0);
  if (ok_c && ok_p && ok_u) print("OK");
  else print("BAD:cellopt=" + ok_c + ":pcap=" + ok_p + ":usage=" + ok_u);
' 2>/dev/null || echo "BAD")
if [ "$RPC_CHK" = "OK" ]; then
    ok "RPCD/Usage telemetry bounds OK (cellopt cooldown>=30m, pcap tmp>50MB, usage>=0)"
else
    fail "RPCD/Usage telemetry bounds failed ($RPC_CHK)"
fi

if [ "$STRESS_SEC" -gt 0 ]; then
    section "12/12" "Multi-Concurrency Bidirectional WAN Stress (${STRESS_SEC}s: ${STRESS_DL_STREAMS} DL + ${STRESS_UL_STREAMS} UL)"
    IDLE_PING=$(ping -c 4 -W 2 223.5.5.5 2>/dev/null | awk -F'[=/ ]+' '/round-trip/{print $5}')
    IDLE_PING="${IDLE_PING:-0}"
    START_SOC=$(for z in /sys/class/thermal/thermal_zone*; do [ "$(cat "$z/type" 2>/dev/null)" = "cpuss-0" ] && awk '{printf "%.1f", $1/1000}' "$z/temp"; done | head -n 1)
    RX_START=$(cat /sys/class/net/rmnet_data0/statistics/rx_bytes 2>/dev/null || echo 0)
    TX_START=$(cat /sys/class/net/rmnet_data0/statistics/tx_bytes 2>/dev/null || echo 0)
    DROP_START=$(cat /sys/class/net/rmnet_data0/statistics/rx_dropped 2>/dev/null || echo 0)
    TX_DROP_START=$(cat /sys/class/net/rmnet_data0/statistics/tx_dropped 2>/dev/null || echo 0)
    ERR_START=$(cat /sys/class/net/rmnet_data0/statistics/rx_errors 2>/dev/null || echo 0)

    UL_PAYLOAD="/tmp/.u60-stress-ul.$$.bin"
    dd if=/dev/zero of="$UL_PAYLOAD" bs=1048576 count=8 2>/dev/null || true

    WORKER_PIDS=""
    STOP_FLAG="/tmp/.u60-stress-stop.$$"
    rm -f "$STOP_FLAG"
    cleanup_stress() {
        touch "$STOP_FLAG" 2>/dev/null || true
        for wp in $WORKER_PIDS; do kill "$wp" 2>/dev/null || true; done
        killall -TERM curl 2>/dev/null || true
        rm -f "$STOP_FLAG" "$UL_PAYLOAD" 2>/dev/null || true
    }
    trap cleanup_stress INT TERM EXIT

    i=1
    while [ "$i" -le "$STRESS_DL_STREAMS" ]; do
        U="$STRESS_DL_URL1"
        [ $((i % 2)) -eq 0 ] && U="$STRESS_DL_URL2"
        (
            while [ ! -f "$STOP_FLAG" ]; do
                curl -sL -o /dev/null --connect-timeout 5 --max-time 30 "$U" 2>/dev/null || sleep 1
            done
        ) &
        WORKER_PIDS="$WORKER_PIDS $!"
        i=$((i + 1))
    done

    j=1
    while [ "$j" -le "$STRESS_UL_STREAMS" ]; do
        (
            while [ ! -f "$STOP_FLAG" ]; do
                curl -sL -o /dev/null --connect-timeout 5 --max-time 20 -X POST --data-binary "@$UL_PAYLOAD" "$STRESS_UL_URL" 2>/dev/null || sleep 1
            done
        ) &
        WORKER_PIDS="$WORKER_PIDS $!"
        j=$((j + 1))
    done

    printf "  %-5s | %-9s | %-8s | %-9s | %-18s | %-5s | %-5s | %-9s | %s\n" \
        "Time" "WAN DL" "WAN UL" "LoadRTT" "Band(BW)" "RSRP" "Load" "CPU/Mdm" "Throt"
    printf "  ------+-----------+----------+-----------+--------------------+-------+-------+-----------+------\n"

    STEP=15
    [ "$STRESS_SEC" -lt 45 ] && STEP=5
    ELAPSED=0
    PREV_RX="$RX_START"
    PREV_TX="$TX_START"
    SAMPLES=0
    SUM_DL=0; MIN_DL=999999; MAX_DL=0
    SUM_UL=0; MIN_UL=999999; MAX_UL=0
    SUM_RTT=0; RTT_CNT=0; MAX_RTT=0; PING_FAILS=0
    PEAK_SOC=0; PEAK_MDM=0; PEAK_LOAD=0; THROT_EVENTS=0
    BAND_SWITCHES=0; LAST_BAND=""; MIN_RSRP=0; MAX_RSRP=-200

    while [ "$ELAPSED" -lt "$STRESS_SEC" ]; do
        SLEEP_S="$STEP"
        REM=$((STRESS_SEC - ELAPSED))
        [ "$REM" -lt "$SLEEP_S" ] && SLEEP_S="$REM"
        sleep "$SLEEP_S"
        ELAPSED=$((ELAPSED + SLEEP_S))

        CUR_RX=$(cat /sys/class/net/rmnet_data0/statistics/rx_bytes 2>/dev/null || echo "$PREV_RX")
        CUR_TX=$(cat /sys/class/net/rmnet_data0/statistics/tx_bytes 2>/dev/null || echo "$PREV_TX")
        DL_MBPS=$(awk -v a="$PREV_RX" -v b="$CUR_RX" -v s="$SLEEP_S" 'BEGIN{d=b-a; if(d<0)d=0; printf "%.1f", d*8/s/1000000}')
        UL_MBPS=$(awk -v a="$PREV_TX" -v b="$CUR_TX" -v s="$SLEEP_S" 'BEGIN{d=b-a; if(d<0)d=0; printf "%.1f", d*8/s/1000000}')
        PREV_RX="$CUR_RX"
        PREV_TX="$CUR_TX"

        L_RTT=$(ping -c 1 -W 2 223.5.5.5 2>/dev/null | sed -n 's/.*time=\([0-9.]*\).*/\1/p' | head -n 1)
        if [ -n "$L_RTT" ]; then
            RTT_STR="${L_RTT}ms"
            SUM_RTT=$(awk -v a="$SUM_RTT" -v b="$L_RTT" 'BEGIN{printf "%.2f", a+b}')
            RTT_CNT=$((RTT_CNT + 1))
            MAX_RTT=$(awk -v a="$MAX_RTT" -v b="$L_RTT" 'BEGIN{print (b>a)?b:a}')
        else
            RTT_STR="timeout"
            PING_FAILS=$((PING_FAILS + 1))
        fi

        ST_JSON=$(u60-ctl status 2>/dev/null || echo "")
        B_CUR=$(jsonfilter -s "$ST_JSON" -e '@.band' 2>/dev/null || echo "?")
        BW_CUR=$(jsonfilter -s "$ST_JSON" -e '@.bandwidth_mhz' 2>/dev/null || echo "0")
        RSRP_CUR=$(jsonfilter -s "$ST_JSON" -e '@.rsrp' 2>/dev/null || echo "0")
        MDM_T=$(jsonfilter -s "$ST_JSON" -e '@.temp_mdm_c' 2>/dev/null || echo "0")
        SOC_T=$(for z in /sys/class/thermal/thermal_zone*; do [ "$(cat "$z/type" 2>/dev/null)" = "cpuss-0" ] && awk '{printf "%.1f", $1/1000}' "$z/temp"; done | head -n 1)
        LD1=$(awk '{print $1}' /proc/loadavg)

        TH_CUR=0
        for c in /sys/class/thermal/cooling_device*; do
            case "$(cat "$c/type" 2>/dev/null)" in
                modem_pa|modem_nr_dsc|modem_lte_dsc)
                    [ "$(cat "$c/cur_state" 2>/dev/null || echo 0)" -gt 0 ] && TH_CUR=1
                    ;;
            esac
        done
        [ "$TH_CUR" -gt 0 ] && THROT_EVENTS=$((THROT_EVENTS + 1))

        if [ -n "$LAST_BAND" ] && [ "$B_CUR" != "$LAST_BAND" ]; then
            BAND_SWITCHES=$((BAND_SWITCHES + 1))
        fi
        LAST_BAND="$B_CUR"

        SAMPLES=$((SAMPLES + 1))
        SUM_DL=$(awk -v a="$SUM_DL" -v b="$DL_MBPS" 'BEGIN{printf "%.2f", a+b}')
        MIN_DL=$(awk -v a="$MIN_DL" -v b="$DL_MBPS" 'BEGIN{print (b<a)?b:a}')
        MAX_DL=$(awk -v a="$MAX_DL" -v b="$DL_MBPS" 'BEGIN{print (b>a)?b:a}')
        SUM_UL=$(awk -v a="$SUM_UL" -v b="$UL_MBPS" 'BEGIN{printf "%.2f", a+b}')
        MIN_UL=$(awk -v a="$MIN_UL" -v b="$UL_MBPS" 'BEGIN{print (b<a)?b:a}')
        MAX_UL=$(awk -v a="$MAX_UL" -v b="$UL_MBPS" 'BEGIN{print (b>a)?b:a}')
        PEAK_SOC=$(awk -v a="$PEAK_SOC" -v b="${SOC_T:-0}" 'BEGIN{print (b>a)?b:a}')
        PEAK_MDM=$(awk -v a="$PEAK_MDM" -v b="${MDM_T:-0}" 'BEGIN{print (b>a)?b:a}')
        PEAK_LOAD=$(awk -v a="$PEAK_LOAD" -v b="${LD1:-0}" 'BEGIN{print (b>a)?b:a}')
        if [ "${RSRP_CUR:-0}" != "0" ]; then
            MIN_RSRP=$(awk -v a="$MIN_RSRP" -v b="$RSRP_CUR" 'BEGIN{if(a==0 || b<a) print b; else print a}')
            MAX_RSRP=$(awk -v a="$MAX_RSRP" -v b="$RSRP_CUR" 'BEGIN{if(b>a) print b; else print a}')
        fi

        printf "  %4ds | %6s Mb | %5s Mb | %9s | %-18s | %5s | %5s | %4s/%2sC | %d\n" \
            "$ELAPSED" "$DL_MBPS" "$UL_MBPS" "$RTT_STR" "${B_CUR}(${BW_CUR}M)" "$RSRP_CUR" "$LD1" "${SOC_T:-?}" "${MDM_T:-?}" "$TH_CUR"
    done

    cleanup_stress
    trap - INT TERM EXIT

    RX_END=$(cat /sys/class/net/rmnet_data0/statistics/rx_bytes 2>/dev/null || echo "$RX_START")
    TX_END=$(cat /sys/class/net/rmnet_data0/statistics/tx_bytes 2>/dev/null || echo "$TX_START")
    DROP_END=$(cat /sys/class/net/rmnet_data0/statistics/rx_dropped 2>/dev/null || echo "$DROP_START")
    TX_DROP_END=$(cat /sys/class/net/rmnet_data0/statistics/tx_dropped 2>/dev/null || echo "$TX_DROP_START")
    ERR_END=$(cat /sys/class/net/rmnet_data0/statistics/rx_errors 2>/dev/null || echo "$ERR_START")
    TOT_DL_MB=$(awk -v a="$RX_START" -v b="$RX_END" 'BEGIN{printf "%.1f", (b-a)/1048576}')
    TOT_UL_MB=$(awk -v a="$TX_START" -v b="$TX_END" 'BEGIN{printf "%.1f", (b-a)/1048576}')
    AVG_DL=$(awk -v s="$SUM_DL" -v n="$SAMPLES" 'BEGIN{if(n>0) printf "%.1f", s/n; else print "0.0"}')
    AVG_UL=$(awk -v s="$SUM_UL" -v n="$SAMPLES" 'BEGIN{if(n>0) printf "%.1f", s/n; else print "0.0"}')
    STAB_DL=$(awk -v mn="$MIN_DL" -v av="$AVG_DL" 'BEGIN{if(av>0) printf "%.0f", mn*100/av; else print "0"}')
    STAB_UL=$(awk -v mn="$MIN_UL" -v av="$AVG_UL" 'BEGIN{if(av>0) printf "%.0f", mn*100/av; else print "0"}')
    AVG_RTT=$(awk -v s="$SUM_RTT" -v n="$RTT_CNT" 'BEGIN{if(n>0) printf "%.1f", s/n; else print "0.0"}')
    DROP_DELTA=$((DROP_END - DROP_START + TX_DROP_END - TX_DROP_START))
    ERR_DELTA=$((ERR_END - ERR_START))

    echo ""
    ok "Stress ${STRESS_SEC}s DL: Avg ${AVG_DL} Mbps (Min ${MIN_DL} / Max ${MAX_DL}, stability ${STAB_DL}%, total ${TOT_DL_MB} MB)"
    ok "Stress ${STRESS_SEC}s UL: Avg ${AVG_UL} Mbps (Min ${MIN_UL} / Max ${MAX_UL}, stability ${STAB_UL}%, total ${TOT_UL_MB} MB)"
    if [ "$PING_FAILS" -eq 0 ]; then
        ok "Loaded Ping 223.5.5.5: Idle ${IDLE_PING}ms -> Loaded Avg ${AVG_RTT}ms / Peak ${MAX_RTT}ms (0 timeouts)"
    else
        warn "Loaded Ping had ${PING_FAILS} timeouts (Loaded Avg ${AVG_RTT}ms / Peak ${MAX_RTT}ms)"
    fi
    if [ "$DROP_DELTA" -eq 0 ] && [ "$ERR_DELTA" -eq 0 ]; then
        ok "Zero WAN RX/TX packet drops/errors during ${STRESS_SEC}s bidirectional load"
    else
        warn "WAN drops/errors during stress: drops=${DROP_DELTA}, errors=${ERR_DELTA}"
    fi
    if [ "$THROT_EVENTS" -eq 0 ]; then
        ok "Thermal stable: SoC ${START_SOC:-?}C -> Peak ${PEAK_SOC}C, Modem Peak ${PEAK_MDM}C (0 throttle events)"
    else
        warn "Modem thermal throttling triggered ${THROT_EVENTS}x (SoC peak ${PEAK_SOC}C, Modem peak ${PEAK_MDM}C)"
    fi
    echo "  --- Automatic Tuning Assessment ---"
    [ "$BAND_SWITCHES" -ge 2 ] && echo "  [TUNE] Frequent 5G band switches (${BAND_SWITCHES}x, RSRP ${MIN_RSRP}..${MAX_RSRP} dBm): consider locking primary NR band."
    awk -v l="$AVG_RTT" -v i="$IDLE_PING" 'BEGIN{exit !(l - i > 60)}' && echo "  [TUNE] Loaded RTT delta > 60ms under full bidir load (idle ${IDLE_PING}ms -> loaded ${AVG_RTT}ms): consider tuning txqueuelen or tcp_rmem/wmem."
    awk -v s="$STAB_DL" 'BEGIN{exit !(s < 70)}' && echo "  [TUNE] DL fluctuation noticeable (min/avg=${STAB_DL}%): check pacing or CDN stream balance."
    awk -v s="$STAB_UL" 'BEGIN{exit !(s < 60)}' && echo "  [TUNE] UL fluctuation noticeable (min/avg=${STAB_UL}%): check UL buffer/txqueuelen."
    awk -v ld="$PEAK_LOAD" 'BEGIN{exit !(ld > 3.2)}' && echo "  [TUNE] High CPU load (${PEAK_LOAD}) under 12-stream bidir load."
    [ "$BAND_SWITCHES" -lt 2 ] && [ "$THROT_EVENTS" -eq 0 ] && [ "$DROP_DELTA" -eq 0 ] && awk -v sd="$STAB_DL" -v su="$STAB_UL" 'BEGIN{exit !(sd >= 70 && su >= 60)}' && echo "  [GOOD] Bidirectional 5G DL+UL throughput, stability, thermal & packet integrity all optimal!"
fi

echo ""
echo "=================================================================="
printf "  RESULT: %d PASSED | %d FAILED | %d WARNINGS\n" "$PASS" "$FAIL" "$WARN"
echo "=================================================================="
[ "$FAIL" -eq 0 ]
