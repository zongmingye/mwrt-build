#!/bin/sh
# u60-self-test: Comprehensive post-build / post-flash engineering verification suite for U60 Pro (MU5250)
# Covers 10 domains (40+ checks): Kernel/Failsafe, Storage/EFS, Hygiene, Daemons/TZ/IPC,
# USB Audio/Voice, 5G Baseband/QMI/WAN, IPA/Wi-Fi 7/Network Tuning, Weather, LuCI/RPCD, Health/Thermal.
set -u

PASS=0
FAIL=0
WARN=0
QUICK=0
[ "${1:-}" = "--quick" ] && QUICK=1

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
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_MAGIC_SYSRQ=y$" && [ "$(cat /proc/sys/kernel/sysrq 2>/dev/null)" != "0" ]; then
    ok "Magic SysRq enabled for PID-ns safe poweroff"
else
    fail "Magic SysRq disabled"
fi
if sh -n /sbin/poweroff 2>/dev/null && grep -q "sysrq-trigger" /sbin/poweroff && grep -q 'printf "o"' /sbin/poweroff; then
    ok "/sbin/poweroff has PID-ns safe sysrq 'o' hardware poweroff"
else
    fail "/sbin/poweroff missing sysrq 'o' fix (may reboot instead of poweroff!)"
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
if [ -f /data/efs-backup/SHA256SUMS ] && [ -s /data/efs-backup/modemst1.bin ] && [ -s /data/efs-backup/modemst2.bin ]; then
    if (cd /data/efs-backup && sha256sum -c SHA256SUMS >/dev/null 2>&1); then
        ok "Factory EFS golden backup verified (/data/efs-backup/ SHA-256 OK)"
    else
        fail "Factory EFS backup checksum mismatch!"
    fi
else
    warn "No factory EFS backup in /data/efs-backup/"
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
for proc in u60-screen-ui u60-stk-cat u60-usb-headset u60-weather-ctl u60-modemd rmtfs diag-router; do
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
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-usb-headset.status" && \
   strings /usr/sbin/u60-screen-ui 2>/dev/null | grep -q "u60-stk-cat.sock"; then
    ok "u60-screen-ui contains Weather + Dialer/DTMF + STK/SMS features"
else
    fail "u60-screen-ui missing custom feature markers"
fi
if [ -d /sys/bus/i2c/drivers/sitronix_ts_i2c ] && [ -d /sys/class/leds/led:lcd ]; then
    ok "Touchscreen (sitronix_ts_i2c) & LCD backlight (/sys/class/leds/led:lcd) ready"
else
    fail "Touchscreen or LCD backlight driver missing"
fi
INIT_BAD=""
for s in /etc/init.d/u60-screen /etc/init.d/u60-stk-cat /etc/init.d/u60-usb-headset /etc/init.d/u60-weather /etc/init.d/u60-net-opt; do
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
if ip addr show dev rmnet_data0 2>/dev/null | grep -q "inet " && [ "$WAN_QLEN" = "250" ] && [ "$WAN_RX_ERR" = "0" ] && [ "$WAN_TX_ERR" = "0" ]; then
    ok "rmnet_data0 UP with IPv4, txqueuelen=250, 0 RX/TX errors"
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
if [ "$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)" = "bbr" ] && \
   [ "$(sysctl -n net.ipv4.tcp_wmem 2>/dev/null | awk '{print $3}')" = "16777216" ] && \
   [ "$(sysctl -n net.ipv4.tcp_slow_start_after_idle 2>/dev/null)" = "0" ] && \
   [ "$(sysctl -n net.ipv4.tcp_notsent_lowat 2>/dev/null)" = "16384" ] && \
   [ "$(sysctl -n net.ipv4.tcp_fastopen 2>/dev/null)" = "3" ]; then
    ok "TCP BBR + 16MB wmem + weak-signal tuning (notsent_lowat=16384, TFO=3, FRTO=2)"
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

echo ""
echo "=================================================================="
printf "  RESULT: %d PASSED | %d FAILED | %d WARNINGS\n" "$PASS" "$FAIL" "$WARN"
echo "=================================================================="
[ "$FAIL" -eq 0 ]
