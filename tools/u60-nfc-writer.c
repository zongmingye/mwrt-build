/*
 * u60-nfc-writer: Raw NDEF writer/reader for ZTE U60 Pro (MU5250)
 * onboard Fudan Micro FM11NT082C dual-interface NFC EEPROM (i2c-3 @ 0x57, CSN TLMM GPIO 119).
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#ifndef I2C_RETRIES
#define I2C_RETRIES 0x0701
#endif
#ifndef I2C_TIMEOUT
#define I2C_TIMEOUT 0x0702
#endif
#ifndef I2C_SLAVE
#define I2C_SLAVE   0x0703
#endif

#define FM11_I2C_DEV        "/dev/i2c-3"
#define FM11_SLAVE_ADDR     0x57
#define FM11_CSN_GPIO       498
#define FM11_CSN_TLMM_LINE  119
#define FM11_MAX_NDEF_BYTES 850

struct u60_gpiochip_info {
    char name[32];
    char label[32];
    uint32_t lines;
};
struct u60_gpio_v2_line_values {
    uint64_t bits;
    uint64_t mask;
};
struct u60_gpio_v2_line_attribute {
    uint32_t id;
    uint32_t padding;
    union {
        uint64_t flags;
        uint64_t values;
        uint32_t debounce_period_us;
    };
};
struct u60_gpio_v2_line_config_attribute {
    struct u60_gpio_v2_line_attribute attr;
    uint64_t mask;
};
struct u60_gpio_v2_line_config {
    uint64_t flags;
    uint32_t num_attrs;
    uint32_t padding[5];
    struct u60_gpio_v2_line_config_attribute attrs[10];
};
struct u60_gpio_v2_line_request {
    uint32_t offsets[64];
    char consumer[32];
    struct u60_gpio_v2_line_config config;
    uint32_t num_lines;
    uint32_t event_buffer_size;
    uint32_t padding[5];
    int32_t fd;
};

#define U60_GPIO_V2_LINE_FLAG_OUTPUT         (1ULL << 3)
#define U60_GPIO_V2_LINE_ATTR_ID_OUTPUT_VALS 2U
#define U60_GPIO_GET_CHIPINFO_IOCTL          _IOR(0xB4, 0x01, struct u60_gpiochip_info)
#define U60_GPIO_V2_GET_LINE_IOCTL           _IOWR(0xB4, 0x07, struct u60_gpio_v2_line_request)
#define U60_GPIO_V2_LINE_SET_VALUES_IOCTL    _IOWR(0xB4, 0x0F, struct u60_gpio_v2_line_values)

static int g_fm11_line_fd = -1;

static int fm11_open_tlmm_line(uint32_t line_offset, int init_val) {
    for (int idx = 0; idx < 16; idx++) {
        char cpath[64];
        snprintf(cpath, sizeof(cpath), "/dev/gpiochip%d", idx);
        int cfd = open(cpath, O_RDONLY | O_CLOEXEC);
        if (cfd < 0) continue;
        struct u60_gpiochip_info cinfo;
        memset(&cinfo, 0, sizeof(cinfo));
        if (ioctl(cfd, U60_GPIO_GET_CHIPINFO_IOCTL, &cinfo) == 0) {
            bool is_tlmm = (strstr(cinfo.label, "f000000.pinctrl") != NULL) ||
                           (strstr(cinfo.label, "tlmm") != NULL) ||
                           (cinfo.lines == 133);
            if (is_tlmm && line_offset < cinfo.lines) {
                struct u60_gpio_v2_line_request req;
                memset(&req, 0, sizeof(req));
                req.offsets[0] = line_offset;
                snprintf(req.consumer, sizeof(req.consumer), "u60-fm11-csn");
                req.num_lines = 1;
                req.config.flags = U60_GPIO_V2_LINE_FLAG_OUTPUT;
                req.config.num_attrs = 1;
                req.config.attrs[0].attr.id = U60_GPIO_V2_LINE_ATTR_ID_OUTPUT_VALS;
                req.config.attrs[0].attr.values = init_val ? 1ULL : 0ULL;
                req.config.attrs[0].mask = 1ULL;
                if (ioctl(cfd, U60_GPIO_V2_GET_LINE_IOCTL, &req) == 0 && req.fd >= 0) {
                    close(cfd);
                    return req.fd;
                }
            }
        }
        close(cfd);
    }
    return -1;
}

static void fm11_gpio_set(int val) {
    if (g_fm11_line_fd < 0) {
        g_fm11_line_fd = fm11_open_tlmm_line(FM11_CSN_TLMM_LINE, val);
        return;
    }
    struct u60_gpio_v2_line_values lv = { .bits = val ? 1ULL : 0ULL, .mask = 1ULL };
    (void)ioctl(g_fm11_line_fd, U60_GPIO_V2_LINE_SET_VALUES_IOCTL, &lv);
}

static void fm11_gpio_release(void) {
    if (g_fm11_line_fd >= 0) {
        usleep(5000);
        close(g_fm11_line_fd);
        g_fm11_line_fd = -1;
    }
}

static const char *fm11_resolve_i2c_dev(char *buf, size_t cap) {
    DIR *d = opendir("/sys/bus/platform/devices/99c000.i2c");
    if (d) {
        struct dirent *de;
        while ((de = readdir(d)) != NULL) {
            unsigned bus_id = 0;
            if (sscanf(de->d_name, "i2c-%u", &bus_id) == 1) {
                snprintf(buf, cap, "/dev/i2c-%u", bus_id);
                closedir(d);
                return buf;
            }
        }
        closedir(d);
    }
    snprintf(buf, cap, "%s", FM11_I2C_DEV);
    return buf;
}

static int fm11_ee_read(int fd, uint16_t addr, uint8_t *out, size_t len) {
    uint8_t hdr[2] = { (uint8_t)(addr >> 8), (uint8_t)(addr & 0xff) };
    if (write(fd, hdr, 2) != 2) return -1;
    ssize_t r = read(fd, out, len);
    return (r == (ssize_t)len) ? 0 : -1;
}

static int fm11_ee_write_page(int fd, uint16_t addr, const uint8_t *data, size_t len) {
    if (len == 0 || len > 16) return -1;
    uint8_t buf[18];
    buf[0] = (uint8_t)(addr >> 8);
    buf[1] = (uint8_t)(addr & 0xff);
    memcpy(buf + 2, data, len);
    if (write(fd, buf, len + 2) != (ssize_t)(len + 2)) return -1;
    usleep(10000);
    return 0;
}

static int fm11_ee_write(int fd, uint16_t addr, const uint8_t *data, size_t len) {
    size_t off = 0;
    while (off < len) {
        uint16_t cur = (uint16_t)(addr + off);
        size_t page_rem = 16 - (cur & 0x0f);
        size_t chunk = (len - off < page_rem) ? (len - off) : page_rem;
        if (fm11_ee_write_page(fd, cur, data + off, chunk) != 0) return -1;
        off += chunk;
    }
    return 0;
}

static int fm11_write_reg(int fd, uint16_t reg, uint8_t val) {
    uint8_t buf[3] = { (uint8_t)(reg >> 8), (uint8_t)(reg & 0xff), val };
    if (write(fd, buf, 3) != 3) return -1;
    usleep(10000);
    return 0;
}

static int fm11_open(uint8_t uid_out[7]) {
    char i2c_path[64];
    const char *dev = fm11_resolve_i2c_dev(i2c_path, sizeof(i2c_path));
    fm11_gpio_set(1);
    usleep(10000);
    fm11_gpio_set(0);
    usleep(15000);

    int fd = open(dev, O_RDWR);
    if (fd < 0) {
        fm11_gpio_set(1);
        fm11_gpio_release();
        return -1;
    }
    ioctl(fd, I2C_SLAVE, FM11_SLAVE_ADDR);
    ioctl(fd, I2C_TIMEOUT, 20);
    ioctl(fd, I2C_RETRIES, 3);

    uint8_t raw[9] = {0};
    int r = fm11_ee_read(fd, 0x0000, raw, sizeof(raw));
    if (r != 0) {
        usleep(15000);
        r = fm11_ee_read(fd, 0x0000, raw, sizeof(raw));
    }
    if (r != 0) {
        close(fd);
        fm11_gpio_set(1);
        fm11_gpio_release();
        return -1;
    }
    /* FM11 Type 2 UID layout in pages 0..1: bytes 0,1,2 (SN0..SN2), byte 3 (BCC0), bytes 4,5,6,7 (SN3..SN6) */
    uid_out[0] = raw[0]; uid_out[1] = raw[1]; uid_out[2] = raw[2];
    uid_out[3] = raw[4]; uid_out[4] = raw[5]; uid_out[5] = raw[6]; uid_out[6] = raw[7];
    return fd;
}

static void fm11_close(int fd) {
    if (fd >= 0) close(fd);
    fm11_gpio_set(1);
    fm11_gpio_release();
}

static void fmt_uid(const uint8_t uid[7], char out[24]) {
    snprintf(out, 24, "%02X:%02X:%02X:%02X:%02X:%02X:%02X",
             uid[0], uid[1], uid[2], uid[3], uid[4], uid[5], uid[6]);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s <info|write-raw <file>|disable>\n", argv[0]);
        return 1;
    }

    uint8_t uid[7] = {0};
    char uid_s[24] = "";
    int fd = fm11_open(uid);
    if (fd < 0) {
        printf("{\"ok\":false,\"error\":\"FM11NT082C I2C open/probe failed\"}\n");
        return 1;
    }
    fmt_uid(uid, uid_s);

    if (strcmp(argv[1], "info") == 0) {
        uint8_t cc[4] = {0}, hdr[4] = {0};
        fm11_ee_read(fd, 0x000C, cc, 4);
        fm11_ee_read(fd, 0x0010, hdr, 4);
        int ndef_len = 0;
        if (hdr[0] == 0x03) {
            if (hdr[1] == 0xFF) ndef_len = ((int)hdr[2] << 8) | hdr[3];
            else ndef_len = hdr[1];
        }
        int cap = (cc[0] == 0xE1) ? ((int)cc[2] * 8) : 872;
        fm11_close(fd);
        printf("{\"ok\":true,\"chip\":\"FM11NT082C\",\"uid\":\"%s\",\"capacity\":%d,\"ndef_len\":%d}\n",
               uid_s, cap, ndef_len);
        return 0;
    }

    if (strcmp(argv[1], "disable") == 0) {
        uint8_t empty_tlv[4] = { 0x03, 0x00, 0xFE, 0x00 };
        fm11_ee_write(fd, 0x0010, empty_tlv, sizeof(empty_tlv));
        fm11_write_reg(fd, 0x03BF, 0x20);
        fm11_write_reg(fd, 0xFFF4, 0x77);
        fm11_write_reg(fd, 0xFFE6, 0x55);
        fm11_close(fd);
        printf("{\"ok\":true,\"enabled\":false,\"chip\":\"FM11NT082C\",\"uid\":\"%s\"}\n", uid_s);
        return 0;
    }

    if (strcmp(argv[1], "write-raw") == 0 && argc >= 3) {
        FILE *fp = fopen(argv[2], "rb");
        if (!fp) {
            fm11_close(fd);
            printf("{\"ok\":false,\"error\":\"cannot open ndef file\"}\n");
            return 1;
        }
        uint8_t ndef[FM11_MAX_NDEF_BYTES + 4];
        size_t nlen = fread(ndef, 1, FM11_MAX_NDEF_BYTES + 1, fp);
        fclose(fp);
        if (nlen == 0 || nlen > FM11_MAX_NDEF_BYTES) {
            fm11_close(fd);
            printf("{\"ok\":false,\"error\":\"NDEF payload size %zu out of range (1..%d)\"}\n",
                   nlen, FM11_MAX_NDEF_BYTES);
            return 1;
        }

        /* Ensure valid Capability Container at 0x000C (E1 10 6D 00 -> 872 bytes) */
        uint8_t cc[4] = {0};
        if (fm11_ee_read(fd, 0x000C, cc, 4) == 0 && cc[0] != 0xE1) {
            uint8_t def_cc[4] = { 0xE1, 0x10, 0x6D, 0x00 };
            fm11_ee_write(fd, 0x000C, def_cc, 4);
        }

        /* Wrap NDEF message in Type 2 TLV: 0x03 <len> <ndef> 0xFE */
        uint8_t tlv[FM11_MAX_NDEF_BYTES + 16];
        size_t tpos = 0;
        tlv[tpos++] = 0x03;
        if (nlen < 255) {
            tlv[tpos++] = (uint8_t)nlen;
        } else {
            tlv[tpos++] = 0xFF;
            tlv[tpos++] = (uint8_t)((nlen >> 8) & 0xFF);
            tlv[tpos++] = (uint8_t)(nlen & 0xFF);
        }
        memcpy(tlv + tpos, ndef, nlen);
        tpos += nlen;
        tlv[tpos++] = 0xFE;
        while (tpos & 3) tlv[tpos++] = 0x00;

        if (fm11_ee_write(fd, 0x0010, tlv, tpos) != 0) {
            fm11_close(fd);
            printf("{\"ok\":false,\"error\":\"FM11 EEPROM write failed\"}\n");
            return 1;
        }

        /* Readback verification of first 16 bytes */
        uint8_t rb[16] = {0};
        size_t chk = tpos < 16 ? tpos : 16;
        if (fm11_ee_read(fd, 0x0010, rb, chk) != 0 || memcmp(rb, tlv, chk) != 0) {
            fm11_close(fd);
            printf("{\"ok\":false,\"error\":\"FM11 EEPROM readback mismatch\"}\n");
            return 1;
        }

        /* Exit RF silence and reload FM11 RF state machine */
        fm11_write_reg(fd, 0x03BF, 0x00);
        fm11_write_reg(fd, 0xFFF4, 0x77);
        fm11_write_reg(fd, 0xFFE6, 0x55);
        fm11_close(fd);
        printf("{\"ok\":true,\"enabled\":true,\"chip\":\"FM11NT082C\",\"uid\":\"%s\",\"ndef_bytes\":%zu}\n",
               uid_s, nlen);
        return 0;
    }

    fm11_close(fd);
    printf("{\"ok\":false,\"error\":\"unknown command\"}\n");
    return 1;
}
