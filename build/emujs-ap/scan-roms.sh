#!/usr/bin/env bash
# scan-roms.sh — SlothOS on-device EmulatorJS catalog scanner.
#
# Walks /mnt/sdcard/ROMs/{system}/ for each system in cores.conf, generates
# per-ROM play pages from play.template.html, and assembles index.html from
# index.template.html. Idempotent: regenerates from scratch on every run.
#
# Lives at /usr/local/slothos/emujs-server/scan-roms.sh.
# Invoked at boot by slothos-emujs-scan.service and every 5 min by cron.

set -euo pipefail

SERVER_ROOT="${SLOTHOS_EMUJS_ROOT:-/usr/local/slothos/emujs-server}"
ROMS_DIR="${SLOTHOS_ROMS_DIR:-/mnt/sdcard/ROMs}"
CORES_CONF="${SERVER_ROOT}/cores.conf"
PLAY_TEMPLATE="${SERVER_ROOT}/play.template.html"
INDEX_TEMPLATE="${SERVER_ROOT}/index.template.html"

if [ ! -f "${CORES_CONF}" ] || [ ! -f "${PLAY_TEMPLATE}" ] || [ ! -f "${INDEX_TEMPLATE}" ]; then
    echo "scan-roms: missing required files in ${SERVER_ROOT}" >&2
    exit 1
fi

PLAY_OUT="${SERVER_ROOT}/play"
mkdir -p "${PLAY_OUT}"

# Clean stale per-system play dirs so removed ROMs don't leave dangling pages.
rm -rf "${PLAY_OUT:?}"/*

# Helper: slugify a filename (strip extension, replace spaces) for the play page name.
slugify() {
    local base
    base="$(basename "$1")"
    # Strip last extension, replace non [a-zA-Z0-9._-] with _
    base="${base%.*}"
    # printf (not echo) so the trailing newline isn't translated to '_' by tr.
    printf '%s' "${base}" | tr -c '[:alnum:]._-' '_'
}

# Helper: render play.template.html for a single ROM.
# Shells out to python3 — str.replace is literal, so '&' / '\' / '|' in ROM
# titles (e.g. "Tom & Jerry") survive intact. (Bash's ${var//pat/repl} and
# sed both treat & as the matched pattern in the replacement, which mangles
# titles. Python sidesteps it entirely.) Also handles URL-encoding inline.
# Writes output as UTF-8 directly (don't use stdout — on some locales it
# defaults to ASCII and chokes on the ← in the topbar).
render_play_page() {
    local template="$1" title="$2" system="$3" core="$4" filename="$5" out="$6"
    python3 -c '
import sys, urllib.parse
template = open(sys.argv[1], encoding="utf-8").read()
title, system, core, filename, out_path = sys.argv[2:7]
out = template
out = out.replace("@@TITLE@@", title)
out = out.replace("@@SYSTEM@@", system)
out = out.replace("@@SYSTEM_UPPER@@", system.upper())
out = out.replace("@@FILENAME_ENCODED@@", urllib.parse.quote(filename, safe=""))
out = out.replace("@@EJS_CORE@@", core)
with open(out_path, "w", encoding="utf-8") as f:
    f.write(out)
' "$template" "$title" "$system" "$core" "$filename" "$out"
}

# Read cores.conf line by line, skipping comments/blank lines.
# Each line: <system>|<ejs_core>|<.ext1,.ext2,...>
declare -a SYSTEMS=()
while IFS='|' read -r system core exts_raw || [ -n "${system}" ]; do
    # Skip blank and # comment lines.
    [ -z "${system}" ] && continue
    case "${system}" in \#*) continue ;; esac

    SYSTEMS+=("${system}|${core}|${exts_raw}")
done < "${CORES_CONF}"

# Generate per-ROM play pages.
for entry in "${SYSTEMS[@]}"; do
    IFS='|' read -r system core exts_raw <<< "${entry}"
    sys_roms_dir="${ROMS_DIR}/${system}"

    if [ ! -d "${sys_roms_dir}" ]; then
        echo "scan-roms: no ${system}/ dir (${sys_roms_dir}); skipping"
        continue
    fi

    sys_play_dir="${PLAY_OUT}/${system}"
    mkdir -p "${sys_play_dir}"

    # Build find extension args: -name "*.gba" -o -name "*.zip" ...
    IFS=',' read -ra exts <<< "${exts_raw}"
    find_args=()
    first=1
    for ext in "${exts[@]}"; do
        ext="${ext## }"; ext="${ext%% }"  # trim whitespace
        if [ "${first}" -eq 1 ]; then
            find_args+=(-iname "*${ext}")
            first=0
        else
            find_args+=(-o -iname "*${ext}")
        fi
    done

    while IFS= read -r rom_path; do
        [ -z "${rom_path}" ] && continue
        filename="$(basename "${rom_path}")"
        title="${filename%.*}"
        slug="$(slugify "${filename}")"

        out_file="${sys_play_dir}/${slug}.html"
        render_play_page "${PLAY_TEMPLATE}" "${title}" "${system}" "${core}" "${filename}" "${out_file}"
    done < <(find "${sys_roms_dir}" -maxdepth 1 -type f \( "${find_args[@]}" \) | sort)
done

# Assemble index.html by substituting each <!--ROMS_{system}--> placeholder
# with the list of links to that system's play pages.
#
# Per-system blocks are written to temp files and inlined via awk's getline
# — this sidesteps any escaping issues with gsub's special chars (& in ROM
# titles like "Tom & Jerry" would otherwise be mangled).
cp "${INDEX_TEMPLATE}" "${SERVER_ROOT}/index.html"

TMPDIR_SCAN="$(mktemp -d)"
trap 'rm -rf "${TMPDIR_SCAN}"' EXIT

for entry in "${SYSTEMS[@]}"; do
    IFS='|' read -r system core exts_raw <<< "${entry}"
    sys_play_dir="${PLAY_OUT}/${system}"
    block_file="${TMPDIR_SCAN}/block_${system}.html"

    if [ -d "${sys_play_dir}" ]; then
        shopt -s nullglob
        pages=("${sys_play_dir}"/*.html)
        shopt -u nullglob
        if [ "${#pages[@]}" -gt 0 ]; then
            {
                echo '<details open><summary>'"${system}"' ('"${#pages[@]}"')</summary><ul>'
                # Sort pages alphabetically for stable output.
                printf '%s\n' "${pages[@]}" | LC_ALL=C sort | while IFS= read -r page; do
                    [ -z "${page}" ] && continue
                    page_name="$(basename "${page}" .html)"
                    # Read the <title> for nicer display (falls back to slug).
                    disp="$(sed -n 's|.*<title>\(.*\) — SlothOS Play</title>.*|\1|p' "${page}" | head -1)"
                    [ -z "${disp}" ] && disp="${page_name}"
                    echo "<li><a href=\"/play/${system}/${page_name}.html\">${disp}</a></li>"
                done
                echo '</ul></details>'
            } > "${block_file}"
        else
            echo '<details><summary>'"${system}"'</summary><div class="empty">No ROMs found.</div></details>' > "${block_file}"
        fi
    else
        echo '<details><summary>'"${system}"'</summary><div class="empty">No ROMs found.</div></details>' > "${block_file}"
    fi

    placeholder="<!--ROMS_${system}-->"
    awk -v ph="${placeholder}" -v blkfile="${block_file}" '
        index($0, ph) {
            while ((getline line < blkfile) > 0) print line
            close(blkfile)
            next
        }
        { print }
    ' "${SERVER_ROOT}/index.html" > "${SERVER_ROOT}/index.html.tmp" \
        && mv "${SERVER_ROOT}/index.html.tmp" "${SERVER_ROOT}/index.html"
done

# Sanity-check: index.html has at least one play link, or warn loudly.
if ! grep -q 'href="/play/' "${SERVER_ROOT}/index.html"; then
    echo "scan-roms: WARNING — no ROMs discovered under ${ROMS_DIR}." >&2
    echo "           index.html generated but empty. Drop ROMs into ${ROMS_DIR}/{system}/ and re-run." >&2
fi

echo "scan-roms: done. Catalog at ${SERVER_ROOT}/index.html"
