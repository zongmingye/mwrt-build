#!/bin/sh
# u60-self-test: Full post-build / post-flash engineering verification suite for U60 Pro (MU5250)
set -u

PASS=0
FAIL=0
WARN=0

ok()   { PASS=$((PASS + 1)); printf "[PASS] %s\n" "$1"; }
fail() { FAIL=$((FAIL + 1)); printf "[FAIL] %s\n" "$1"; }
warn() { WARN=$((WARN + 1)); printf "[WARN] %s\n" "$1"; }

echo "============================================================"
echo "  U60 Pro (MU5250) Full Engineering Self-Test Suite"
echo "  Kernel: $(uname -r) | Time: $(date '+%Y-%m-%d %H:%M:%S')"
echo "============================================================"

# 1. Kernel config & ZRAM
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_SND_USB_AUDIO=y$"; then ok "Kernel CONFIG_SND_USB_AUDIO=y"; else fail "Missing CONFIG_SND_USB_AUDIO=y"; fi
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_ZRAM=y$" && grep -q zram0 /proc/swaps; then ok "Kernel ZRAM active (/dev/zram0)"; else fail "ZRAM not active"; fi
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_BT="; then fail "Unexpected CONFIG_BT in kernel"; else ok "Zero CONFIG_BT bloat in kernel"; fi
if zcat /proc/config.gz 2>/dev/null | grep -q "^CONFIG_MAGIC_SYSRQ=y$" && [ "$(cat /proc/sys/kernel/sysrq 2>/dev/null)" != "0" ]; then ok "Magic SysRq enabled for PID-ns safe poweroff"; else fail "Magic SysRq disabled"; fi

# 2. Poweroff PID-namespace safety check
if sh -n /sbin/poweroff 2>/dev/null && grep -q "sysrq-trigger" /sbin/poweroff && grep -q 'printf "o"' /sbin/poweroff; then
    ok "/sbin/poweroff has PID-ns safe sysrq 'o' hardware poweroff"
else
    fail "/sbin/poweroff missing sysrq 'o' fix (may reboot instead of poweroff!)"
fi

# 3. NFC disabled & zero custom NFC/BT/OpenClash/Mihomo/WireGuard bloat
NFC_ST=$(/usr/sbin/u60-wifi-mgr nfc-status 2>/dev/null || echo "")
if echo "$NFC_ST" | grep -q '"enabled": false'; then ok "Onboard NFC disabled (RF silence power-save)"; else fail "NFC still enabled: $NFC_ST"; fi
BLOAT=""
for f in /usr/bin/mihomo /etc/init.d/openclash /etc/init.d/u60-bt /usr/sbin/u60-bt-ctl /usr/sbin/u60-clash-ctl /usr/sbin/u60-nfc-writer /usr/sbin/u60-nfc-ctl /www/luci-static/resources/view/u60/nfc.js; do
    [ -e "$f" ] && BLOAT="$BLOAT $f"
done
if [ -z "$BLOAT" ]; then ok "Zero unwanted BT/OpenClash/Mihomo/NFC files"; else fail "Leftover unwanted files:$BLOAT"; fi

# 4. Core daemons & IPC sockets
for proc in u60-screen-ui u60-stk-cat u60-usb-headset u60-weather-ctl; do
    if pidof "$proc" >/dev/null 2>&1; then ok "Daemon running: $proc (PID $(pidof $proc))"; else fail "Daemon NOT running: $proc"; fi
done
SYS_TZ=$(tr -d '\r\n' < /etc/TZ 2>/dev/null || echo "")
SCR_PID=$(pidof u60-screen-ui | awk '{print $1}')
SCR_TZ=$(tr '\0' '\n' < "/proc/${SCR_PID:-0}/environ" 2>/dev/null | sed -n 's/^TZ=//p' | head -n 1)
if [ -n "$SYS_TZ" ] && [ "$SCR_TZ" = "$SYS_TZ" ]; then
    ok "Screen UI timezone synced (TZ=$SCR_TZ, local=$(date '+%H:%M:%S'))"
else
    fail "Screen UI timezone mismatch (sys=/etc/TZ='$SYS_TZ', u60-screen-ui TZ='$SCR_TZ')"
fi
if grep -q "/tmp/u60-stk-cat.sock" /proc/net/unix && [ "$(grep -c '/tmp/u60-stk-cat.sock' /proc/net/unix)" -ge 2 ]; then
    ok "u60-screen-ui <-> u60-stk-cat Unix socket ESTABLISHED"
else
    fail "u60-stk-cat.sock not connected"
fi
if strings /usr/sbin/u60-stk-cat 2>/dev/null | grep -q "MENU_SEL"; then ok "u60-stk-cat has STK menu + cmd=0x26 support"; else fail "u60-stk-cat missing MENU_SEL"; fi

# 5. Hardware offload & u60-net-opt performance tuning
IPA_ST=$(u60-ipa-accel status 2>/dev/null || echo "")
if echo "$IPA_ST" | grep -q '"wdi3_active":true'; then ok "IPAv6.0 + WDI3_V2 hardware offload ACTIVE"; else warn "IPAv6.0/WDI3 offload not active"; fi
if [ "$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null)" = "bbr" ] && \
   [ "$(sysctl -n net.ipv4.tcp_wmem 2>/dev/null | awk '{print $3}')" = "16777216" ] && \
   [ "$(sysctl -n net.ipv4.tcp_slow_start_after_idle 2>/dev/null)" = "0" ]; then
    ok "TCP BBR + 16MB wmem + slow_start_after_idle=0 active"
else
    fail "TCP tuning not applied"
fi
IRQ114_AFF=$(cat /proc/irq/114/smp_affinity 2>/dev/null || echo "")
if [ "$IRQ114_AFF" = "8" ] || [ "$IRQ114_AFF" = "2" ]; then
    ok "Wi-Fi 7 ath12k DP_EXT_IRQ spread off CPU0 (irq114 affinity=$IRQ114_AFF)"
else
    warn "Wi-Fi 7 IRQ affinity=$IRQ114_AFF (expected 8 or 2)"
fi

# 6. Weather service (egress IP location + 5-day forecast)
if [ -s /tmp/u60-weather.state ] && grep -q "^ok=1$" /tmp/u60-weather.state && grep -q "^days=5$" /tmp/u60-weather.state; then
    WCITY=$(awk -F= '/^city=/{print $2}' /tmp/u60-weather.state)
    WTEMP=$(awk -F= '/^temp=/{print $2}' /tmp/u60-weather.state)
    ok "Weather live: ${WCITY} ${WTEMP}C (5-day forecast)"
else
    fail "Weather state invalid or missing"
fi

# 7. LuCI RPCD backends (u60.iperf & u60.pcap) + functional smoke tests
if ubus call u60.iperf status 2>/dev/null | grep -q '"installed": true'; then
    ok "RPCD u60.iperf status OK"
else
    fail "RPCD u60.iperf failed"
fi
if ubus call u60.pcap status 2>/dev/null | grep -q '"tmp_free_mb"'; then
    ubus call u60.pcap start '{"iface":"lo","ip":"","port":"53","proto":"udp","max_mb":5,"max_sec":5,"use_ims":0,"custom":""}' >/dev/null 2>&1
    sleep 1
    ST_CAP=$(ubus call u60.pcap status 2>/dev/null || echo "")
    ubus call u60.pcap stop >/dev/null 2>&1
    ubus call u60.pcap delete_all >/dev/null 2>&1
    if echo "$ST_CAP" | grep -q '"error": ""'; then ok "RPCD u60.pcap start/stop/delete smoke test OK"; else fail "u60.pcap smoke test error"; fi
else
    fail "RPCD u60.pcap failed"
fi

# 8. Memory & Thermal health
AVAIL_MB=$(awk '/MemAvailable:/{print int($2/1024)}' /proc/meminfo)
if [ "${AVAIL_MB:-0}" -ge 800 ]; then ok "Healthy free memory: ${AVAIL_MB} MiB available"; else warn "Low memory: ${AVAIL_MB} MiB"; fi
CPU_TEMP=$(for z in /sys/class/thermal/thermal_zone*; do [ "$(cat $z/type 2>/dev/null)" = "cpuss-0" ] && awk '{printf "%.1f", $1/1000}' "$z/temp"; done | head -n 1)
ok "SoC CPU temperature: ${CPU_TEMP:-?}C"

echo "============================================================"
printf "  RESULT: %d PASSED | %d FAILED | %d WARNINGS\n" "$PASS" "$FAIL" "$WARN"
echo "============================================================"
[ "$FAIL" -eq 0 ]
