#!/usr/bin/env python3
"""Idempotent patcher for U60 Pro touchscreen warm-boot recovery & CPU hygiene.

Usage:
    python3 tools/patch-u60-touch-cpu.py <target-root>

Works on both the CI source tree (`src/` containing `kernel-7.3.9/` and
`rootfs-overlay/`) and a live rootfs (`/`).
"""
from pathlib import Path
import sys


def resolve(root: Path, rel_overlay: str, rel_live: str) -> Path:
    p = root / rel_overlay
    if p.is_file():
        return p
    return root / rel_live


def patch_sitronix(root: Path) -> None:
    p = root / "kernel-7.3.9" / "sitronix_mu5250_ts.c"
    if not p.is_file():
        return
    s = p.read_text("utf-8")
    changed = False

    if "msleep(85);" in s:
        s = s.replace("msleep(85);", "msleep(100);", 1)
        changed = True
    elif "msleep(55);" in s:
        s = s.replace("msleep(55);", "msleep(100);", 1)
        changed = True
    elif "msleep(100);" not in s:
        raise AssertionError("sitronix_hw_reset msleep anchor not found")

    if "u60-touch-probe-retry" not in s:
        upstream_loop = "\tfor (attempt = 0; attempt < 5; attempt++) {"
        if upstream_loop in s:
            s = s.replace(
                upstream_loop,
                "\t/* u60-touch-probe-retry: upstream 5-attempt + i2c_recover_bus preserved, reset settle 100ms */\n"
                + upstream_loop,
                1,
            )
            changed = True
        else:
            old_probe = (
                "\tsitronix_hw_reset(ts);\n\n"
                "\tret = sitronix_read_device_info(ts);\n"
                "\tif (ret < 0)\n"
                '\t\treturn dev_err_probe(dev, ret, "failed to communicate with Sitronix touch IC\\n");'
            )
            new_probe = (
                "\t/* u60-touch-probe-retry: warm-reboot from Stock OS may leave touch IC settling >55ms */\n"
                "\tfor (i = 0; i < 3; i++) {\n"
                "\t\tsitronix_hw_reset(ts);\n"
                "\t\tret = sitronix_read_device_info(ts);\n"
                "\t\tif (ret == 0)\n"
                "\t\t\tbreak;\n"
                '\t\tdev_warn(dev, "Sitronix probe attempt %d/3 failed (%d), retrying...\\n", i + 1, ret);\n'
                "\t\tmsleep(60);\n"
                "\t}\n"
                "\tif (ret < 0)\n"
                '\t\treturn dev_err_probe(dev, ret, "failed to communicate with Sitronix touch IC\\n");'
            )
            assert old_probe in s, "sitronix_mu5250_probe anchor not found"
            s = s.replace(old_probe, new_probe, 1)
            changed = True

    if changed:
        p.write_text(s, "utf-8")
        print(f"[patch-u60-touch-cpu] Patched {p} (msleep 100ms + probe retry)")
    else:
        print(f"[patch-u60-touch-cpu] Already patched: {p}")


def patch_u60_screen_init(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/etc/init.d/u60-screen", "etc/init.d/u60-screen")
    if not p.is_file():
        raise AssertionError(f"missing u60-screen init script under {root}")
    s = p.read_text("utf-8")
    if "u60-touch-rebind-guard" in s:
        print(f"[patch-u60-touch-cpu] Already patched: {p}")
        return
    new_upstream_block = (
        "\tif [ -d /sys/bus/i2c/drivers/sitronix_ts_i2c ]; then\n"
        "\t\tif [ -d /sys/bus/i2c/devices/1-0055 ] && [ ! -e /sys/bus/i2c/devices/1-0055/driver ]; then\n"
        "\t\t\techo 1-0055 > /sys/bus/i2c/drivers/sitronix_ts_i2c/bind 2>/dev/null || :\n"
        "\t\tfi"
    )
    if new_upstream_block in s:
        repl = (
            "\tif [ -d /sys/bus/i2c/drivers/sitronix_ts_i2c ]; then\n"
            "\t\t# u60-touch-rebind-guard: retry built-in Sitronix I2C touch IC bind up to 3x on warm-boot\n"
            "\t\tif [ -d /sys/bus/i2c/devices/1-0055 ] && [ ! -e /sys/bus/i2c/devices/1-0055/driver ]; then\n"
            "\t\t\tfor _try in 1 2 3; do\n"
            '\t\t\t\techo "1-0055" > /sys/bus/i2c/drivers/sitronix_ts_i2c/bind 2>/dev/null || :\n'
            "\t\t\t\t[ -e /sys/bus/i2c/devices/1-0055/driver ] && break\n"
            "\t\t\t\tsleep 1\n"
            "\t\t\tdone\n"
            "\t\tfi"
        )
        p.write_text(s.replace(new_upstream_block, repl, 1), "utf-8")
        print(f"[patch-u60-touch-cpu] Patched {p} (upgraded upstream bind to 3x u60-touch-rebind-guard)")
        return
    anchor = (
        "\t\tchroot /proc/1/root /sbin/insmod /lib/modules/sitronix-ts.ko >/dev/null 2>&1 || :\n"
        "\tfi"
    )
    assert anchor in s, f"insmod anchor not found in {p}"
    inject = anchor + """

\t# u60-touch-rebind-guard: auto-rebind built-in Sitronix I2C touch IC if warm-boot probe returned -ENXIO
\tif [ -d /sys/bus/i2c/drivers/sitronix_ts_i2c ] && \\
\t   [ -d /sys/bus/i2c/devices/1-0055 ] && \\
\t   [ ! -e /sys/bus/i2c/devices/1-0055/driver ]; then
\t\tfor _try in 1 2 3; do
\t\t\techo "1-0055" > /sys/bus/i2c/drivers/sitronix_ts_i2c/bind 2>/dev/null || :
\t\t\t[ -e /sys/bus/i2c/devices/1-0055/driver ] && break
\t\t\tsleep 1
\t\tdone
\tfi"""
    p.write_text(s.replace(anchor, inject, 1), "utf-8")
    print(f"[patch-u60-touch-cpu] Patched {p} (u60-touch-rebind-guard)")


def patch_u60_ctl(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/bin/u60-ctl", "usr/bin/u60-ctl")
    if not p.is_file():
        raise AssertionError(f"missing u60-ctl under {root}")
    s = p.read_text("utf-8")
    new_line = "spawn_detached(`/bin/nice -n 10 ${QMI_DIAG} stream-neighbors ${NBR_JSON} ${NBR_ACTIVE} 15`, '/tmp/u60-nbr.log');"
    if new_line in s:
        print(f"[patch-u60-touch-cpu] Already patched: {p}")
        return
    old_line = "spawn_detached(`${QMI_DIAG} stream-neighbors ${NBR_JSON} ${NBR_ACTIVE} 45`, '/tmp/u60-nbr.log');"
    assert old_line in s, f"stream-neighbors anchor not found in {p}"
    p.write_text(s.replace(old_line, new_line, 1), "utf-8")
    print(f"[patch-u60-touch-cpu] Patched {p} (stream-neighbors nice -n 10, 15s TTL)")


def patch_voice_env(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/libexec/u60-voice-env.sh", "usr/libexec/u60-voice-env.sh")
    if not p.is_file():
        raise AssertionError(f"missing u60-voice-env.sh under {root}")
    s = p.read_text("utf-8")
    changed = False

    old1 = "exec /usr/sbin/chroot /proc/1/root /sbin/ujail -n diag-router"
    new1 = "exec /bin/nice -n 10 /usr/sbin/chroot /proc/1/root /sbin/ujail -n diag-router"
    if new1 not in s:
        assert old1 in s, f"diag-router ujail anchor not found in {p}"
        s = s.replace(old1, new1, 1)
        changed = True

    old2 = 'exec "$LOADER" --library-path "$LIBPATH" /proc/1/root/usr/bin/diag-router'
    new2 = 'exec /bin/nice -n 10 "$LOADER" --library-path "$LIBPATH" /proc/1/root/usr/bin/diag-router'
    if new2 not in s:
        assert old2 in s, f"diag-router direct exec anchor not found in {p}"
        s = s.replace(old2, new2, 1)
        changed = True

    if changed:
        p.write_text(s, "utf-8")
        print(f"[patch-u60-touch-cpu] Patched {p} (diag-router nice -n 10)")
    else:
        print(f"[patch-u60-touch-cpu] Already patched: {p}")


def patch_neighbors_js(root: Path) -> None:
    p = resolve(
        root,
        "rootfs-overlay/www/luci-static/resources/view/u60/neighbors.js",
        "www/luci-static/resources/view/u60/neighbors.js",
    )
    if not p.is_file():
        raise AssertionError(f"missing neighbors.js under {root}")
    s = p.read_text("utf-8")
    new_line = "var canStreamNbr = wantNbrLive && this.nbrStreaming && !document.hidden && (Date.now() >= this.lockBusyUntil);"
    if new_line in s:
        print(f"[patch-u60-touch-cpu] Already patched: {p}")
        return
    old_line = "var canStreamNbr = wantNbrLive && this.nbrStreaming && (Date.now() >= this.lockBusyUntil);"
    assert old_line in s, f"canStreamNbr anchor not found in {p}"
    p.write_text(s.replace(old_line, new_line, 1), "utf-8")
    print(f"[patch-u60-touch-cpu] Patched {p} (pause stream-neighbors when document.hidden)")


def patch_shutdown_stk(root: Path) -> None:
    """Ensure /sbin/reboot and /sbin/poweroff gracefully SIGTERM u60-stk-cat before hard reset/poweroff."""
    for rel_o, rel_l, old, new in (
        (
            "rootfs-overlay/sbin/reboot",
            "sbin/reboot",
            "killall -TERM u60-modemd u60-screen-ui tailscaled 2>/dev/null || :",
            "killall -TERM u60-stk-cat u60-modemd u60-screen-ui tailscaled 2>/dev/null || :",
        ),
        (
            "rootfs-overlay/sbin/poweroff",
            "sbin/poweroff",
            "killall -TERM u60-modemd tailscaled 2>/dev/null || :",
            "killall -TERM u60-stk-cat u60-modemd tailscaled 2>/dev/null || :",
        ),
    ):
        p = resolve(root, rel_o, rel_l)
        if not p.is_file():
            continue
        s = p.read_text("utf-8")
        if new in s:
            print(f"[patch-u60-touch-cpu] Already patched: {p}")
            continue
        if old in s:
            p.write_text(s.replace(old, new, 1), "utf-8")
            print(f"[patch-u60-touch-cpu] Patched {p} (SIGTERM u60-stk-cat before shutdown)")


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <target-root>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    patch_sitronix(root)
    patch_u60_screen_init(root)
    patch_u60_ctl(root)
    patch_voice_env(root)
    patch_neighbors_js(root)
    patch_shutdown_stk(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
