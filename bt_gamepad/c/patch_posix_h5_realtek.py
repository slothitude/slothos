#!/usr/bin/env python3
"""Patch BTstack port/posix-h5 to compile + dispatch the Realtek driver.

Idempotent: detects prior patching and skips. Run from device:
    python3 /tmp/patch_posix_h5_realtek.py
"""
import os
import sys

PORT_DIR = "/usr/local/src/btstack/port/posix-h5"
FW_DIR = "/lib/firmware/rtl_bt"
FW_FILE = f"{FW_DIR}/rtlbt_fw"
CFG_FILE = f"{FW_DIR}/rtlbt_config"


def patch_makefile():
    path = f"{PORT_DIR}/Makefile"
    with open(path) as f:
        s = f.read()
    if "btstack_chipset_realtek.c" in s:
        print("Makefile: already patched")
        return
    # Add realtek source after tc3566x in CORE block
    s = s.replace(
        "\tbtstack_chipset_tc3566x.c \\\n",
        "\tbtstack_chipset_tc3566x.c \\\n\tbtstack_chipset_realtek.c \\\n",
        1,
    )
    # Add realtek include path
    s = s.replace(
        "-I$(BTSTACK_ROOT)/chipset/tc3566x \\\n",
        "-I$(BTSTACK_ROOT)/chipset/tc3566x \\\n\t-I$(BTSTACK_ROOT)/chipset/realtek \\\n",
        1,
    )
    # Add realtek VPATH
    s = s.replace(
        "VPATH += ${BTSTACK_ROOT}/chipset/tc3566x\n",
        "VPATH += ${BTSTACK_ROOT}/chipset/tc3566x\nVPATH += ${BTSTACK_ROOT}/chipset/realtek\n",
        1,
    )
    with open(path, "w") as f:
        f.write(s)
    print("Makefile: patched")


MAIN_C_PATCH_MARKER = "/* SLOTHOS_REALTEK_PATCH */"


def patch_main_c():
    path = f"{PORT_DIR}/main.c"
    with open(path) as f:
        s = f.read()
    if MAIN_C_PATCH_MARKER in s:
        print("main.c: already patched")
        return

    # 1. include header after tc3566x include
    s = s.replace(
        '#include "btstack_chipset_tc3566x.h"\n',
        '#include "btstack_chipset_tc3566x.h"\n'
        '#include "btstack_chipset_realtek.h"\n'
        f"{MAIN_C_PATCH_MARKER}\n",
        1,
    )

    # 2. Insert Realtek case before Broadcom case in local_version_information_handler.
    # Broadcom branch text we anchor on:
    broadcom_anchor = (
        '        case BLUETOOTH_COMPANY_ID_BROADCOM_CORPORATION:   \n'
        '            printf("Broadcom chipset. Not supported by posix-h5 port, please use port/posix-h5-bcm\\n");\n'
        '            exit(10);\n'
        '            break;\n'
    )
    realtek_case = (
        '        case BLUETOOTH_COMPANY_ID_REALTEK_SEMICONDUCTOR_CORPORATION:\n'
        '            printf("Realtek chipset. Wiring up btstack_chipset_realtek.\\n");\n'
        '            use_fast_uart();\n'
        f'            btstack_chipset_realtek_set_firmware_file_path("{FW_FILE}");\n'
        f'            btstack_chipset_realtek_set_config_file_path("{CFG_FILE}");\n'
        '            hci_set_chipset(btstack_chipset_realtek_instance());\n'
        '            break;\n'
    )
    if broadcom_anchor not in s:
        print("main.c: ERROR — cannot find Broadcom anchor block", file=sys.stderr)
        sys.exit(1)
    s = s.replace(broadcom_anchor, realtek_case + broadcom_anchor, 1)

    with open(path, "w") as f:
        f.write(s)
    print("main.c: patched")


if __name__ == "__main__":
    if not os.path.isdir(PORT_DIR):
        print(f"ERROR: {PORT_DIR} not found", file=sys.stderr)
        sys.exit(2)
    patch_makefile()
    patch_main_c()
    print("Done.")
