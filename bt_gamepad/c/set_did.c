// set_did.c — set Bluetooth DeviceID via raw mgmt socket.
//
// BlueZ auto-generates a PnP SDP record from the controller's mgmt DeviceID.
// On this Realtek adapter the default values are bogus (VendorIDSource=0x1D6B
// instead of 1=BT-SIG or 2=USB-IF). Windows 11 uses the PNP VID/PID for
// HidBth driver matching and rejects unknown vendors with Problem 0xA /
// STATUS_UNSUCCESSFUL.
//
// btmgmt did silently no-ops on this chip (kernel returns the legacy
// "Set Dev Class succeeded" string but reads back 0). This helper opens a
// raw HCI control socket and sends MGMT_OP_SET_DEV_ID directly, which
// forces BlueZ to refresh its PNP record from the new values.
//
// Compile on device: gcc -O2 -o set_did set_did.c
// Run: ./set_did 2 0x2DC8 0x6101 0x0100
//   args: source vendor product version (source: 1=BT-SIG, 2=USB-IF)

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/socket.h>
#include <errno.h>

#define AF_BLUETOOTH 31
#define BTPROTO_HCI 1
#define HCI_CHANNEL_CONTROL 1

#define MGMT_OP_SET_DEV_ID 0x0023

struct sockaddr_hci {
    unsigned short hci_family;
    unsigned short hci_dev;
    unsigned short hci_channel;
};

struct mgmt_hdr {
    unsigned short opcode;
    unsigned short index;
    unsigned short len;
} __attribute__((packed));

struct mgmt_cp_set_dev_id {
    unsigned short source;
    unsigned short vendor;
    unsigned short product;
    unsigned short version;
} __attribute__((packed));

int main(int argc, char **argv) {
    if (argc != 5) {
        fprintf(stderr, "usage: %s <source> <vendor> <product> <version>\n", argv[0]);
        fprintf(stderr, "  all args hex, source: 1=BT-SIG, 2=USB-IF\n");
        return 1;
    }
    unsigned short source = (unsigned short)strtoul(argv[1], NULL, 0);
    unsigned short vendor = (unsigned short)strtoul(argv[2], NULL, 0);
    unsigned short product = (unsigned short)strtoul(argv[3], NULL, 0);
    unsigned short version = (unsigned short)strtoul(argv[4], NULL, 0);

    int fd = socket(AF_BLUETOOTH, SOCK_RAW | SOCK_CLOEXEC, BTPROTO_HCI);
    if (fd < 0) {
        perror("socket");
        return 2;
    }

    struct sockaddr_hci addr;
    memset(&addr, 0, sizeof(addr));
    addr.hci_family = AF_BLUETOOTH;
    addr.hci_dev = 0;
    addr.hci_channel = HCI_CHANNEL_CONTROL;
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(fd);
        return 3;
    }

    struct mgmt_hdr hdr;
    struct mgmt_cp_set_dev_id cp;
    hdr.opcode = MGMT_OP_SET_DEV_ID;
    hdr.index = 0;
    hdr.len = sizeof(cp);
    cp.source = source;
    cp.vendor = vendor;
    cp.product = product;
    cp.version = version;

    unsigned char buf[sizeof(hdr) + sizeof(cp)];
    memcpy(buf, &hdr, sizeof(hdr));
    memcpy(buf + sizeof(hdr), &cp, sizeof(cp));

    ssize_t n = write(fd, buf, sizeof(buf));
    if (n < 0) {
        perror("write");
        close(fd);
        return 4;
    }

    // Read response — mgmt socket returns: hdr + status (u8) + param
    unsigned char rsp[256];
    usleep(500000);
    ssize_t r = read(fd, rsp, sizeof(rsp));
    if (r < (ssize_t)(sizeof(hdr) + 1)) {
        fprintf(stderr, "short response: %zd bytes\n", r);
        close(fd);
        return 5;
    }

    unsigned short rsp_opcode = (unsigned short)(rsp[0] | (rsp[1] << 8));
    unsigned char status = rsp[sizeof(hdr)];
    printf("MGMT response: opcode=0x%04x status=0x%02x (%s)\n",
           rsp_opcode, status, status == 0 ? "OK" : "ERROR");

    close(fd);
    return status == 0 ? 0 : 6;
}
