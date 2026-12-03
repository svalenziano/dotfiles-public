#!/usr/bin/env bash
# =============================================================================
#  minipc-qc.sh — one-and-done health check for a used PC, run from an
#  Ubuntu Live USB before installing an OS (Ubuntu / Debian / HAOS / Proxmox).
#
#  Usage:   sudo bash minipc-qc.sh [options]
#
#  Options:
#    --quick          5-min stress test, skip memtester            (~10 min total)
#    --stress-min N   length of CPU/RAM stress test in minutes     (default 20)
#    --no-mem         skip the in-OS memtester pass
#    --upload         upload an anonymized hw-probe report to linux-hardware.org
#    --no-install     don't apt-install tools (use whatever is already present)
#
#  Output: a report folder in the user's home with full logs + SUMMARY.txt.
#  NOTE: a Live USB home folder lives in RAM — copy the folder to another USB
#  stick before rebooting if you want to keep it.
#
#  This script only READS from internal drives (SMART self-tests are
#  non-destructive). It never partitions, formats or writes to them.
# =============================================================================
set -u

# ---------- options ----------
STRESS_MIN=20; RUN_MEM=1; UPLOAD=0; INSTALL=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --quick)       STRESS_MIN=5; RUN_MEM=0 ;;
    --stress-min)  STRESS_MIN="${2:?}"; shift ;;
    --no-mem)      RUN_MEM=0 ;;
    --upload)      UPLOAD=1 ;;
    --no-install)  INSTALL=0 ;;
    -h|--help)     sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
  shift
done

if [[ $EUID -ne 0 ]]; then
  echo "Please run with sudo:  sudo bash $0 $*"; exit 1
fi

# ---------- output setup ----------
USER_HOME=$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)
OUT="${USER_HOME:-/root}/minipc-qc-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
LOG="$OUT/full-log.txt"
exec > >(tee -a "$LOG") 2>&1

PASS=(); WARN=(); FAIL=(); INFO=()
pass(){ PASS+=("$1"); echo "  [PASS] $1"; }
warn(){ WARN+=("$1"); echo "  [WARN] $1"; }
fail(){ FAIL+=("$1"); echo "  [FAIL] $1"; }
info(){ INFO+=("$1"); echo "  [INFO] $1"; }
hdr(){ echo; echo "=================================================================="; echo " $1"; echo "=================================================================="; }
have(){ command -v "$1" >/dev/null 2>&1; }

START_TS=$(date +%s)
hdr "Mini PC QC — started $(date)"
echo "Report folder: $OUT"
echo "Stress test: ${STRESS_MIN} min | memtester: $([[ $RUN_MEM == 1 ]] && echo yes || echo no) | hw-probe upload: $([[ $UPLOAD == 1 ]] && echo yes || echo no)"

# =============================================================================
hdr "1. Installing tools"
# =============================================================================
if [[ $INSTALL == 1 ]]; then
  export DEBIAN_FRONTEND=noninteractive
  if have add-apt-repository; then add-apt-repository -y universe >/dev/null 2>&1; fi
  apt-get update -qq || warn "apt update failed — is the network connected?"
  # --no-install-recommends stops smartmontools from dragging in postfix
  apt-get install -y -qq --no-install-recommends \
    smartmontools nvme-cli lm-sensors stress-ng memtester inxi dmidecode \
    pciutils usbutils ethtool mokutil fwupd util-linux >/dev/null 2>&1 \
    || warn "Some packages failed to install (checks using them will be skipped)"
  # hwclock moved to util-linux-extra in Ubuntu 24.04
  apt-get install -y -qq --no-install-recommends util-linux-extra >/dev/null 2>&1
  if [[ $UPLOAD == 1 ]]; then
    apt-get install -y -qq --no-install-recommends hw-probe >/dev/null 2>&1 \
      || warn "hw-probe could not be installed"
  fi
  have sensors-detect && yes "" | sensors-detect --auto >/dev/null 2>&1
fi
echo "  done."

# =============================================================================
hdr "2. System inventory (compare against the eBay listing)"
# =============================================================================
{
  if have inxi; then inxi -Fxxz -c0; else lscpu; free -h; lsblk; fi
} | tee "$OUT/inventory.txt"

echo; echo "--- Memory modules ---"
dmidecode -t memory 2>/dev/null \
  | grep -E "^\s+(Size|Type|Speed|Configured Memory Speed|Manufacturer|Part Number|Locator):" \
  | grep -v "No Module Installed" | tee "$OUT/memory-modules.txt"
SLOTS_TOTAL=$(dmidecode -t memory 2>/dev/null | grep -c "^Memory Device")
SLOTS_USED=$(dmidecode -t memory 2>/dev/null | grep -E "^\s+Size:" | grep -vc "No Module")
MEM_GB=$(awk '/MemTotal/{printf "%.1f", $2/1048576}' /proc/meminfo)
info "RAM: ${MEM_GB} GB visible to OS, ${SLOTS_USED}/${SLOTS_TOTAL} slots populated"

CPU_MODEL=$(lscpu | awk -F: '/Model name/{gsub(/^ +/,"",$2); print $2; exit}')
CPU_THREADS=$(nproc)
info "CPU: ${CPU_MODEL} (${CPU_THREADS} threads)"

if grep -qE 'vmx|svm' /proc/cpuinfo; then
  pass "CPU virtualization (VT-x/AMD-V) is enabled — good for Proxmox/VMs"
else
  warn "CPU virtualization flag not visible — may be disabled in BIOS (only matters for VMs/Proxmox)"
fi

# =============================================================================
hdr "3. Firmware / BIOS / boot mode"
# =============================================================================
dmidecode -t bios -t system 2>/dev/null | grep -E "Vendor|Version|Release Date|Manufacturer|Product Name|Serial Number" \
  | tee "$OUT/bios.txt"
BIOS_DATE=$(dmidecode -s bios-release-date 2>/dev/null)
info "BIOS release date: ${BIOS_DATE:-unknown}"

if [[ -d /sys/firmware/efi ]]; then
  pass "Booted in UEFI mode (required for HAOS)"
else
  warn "Booted in Legacy/CSM mode — HAOS needs UEFI; switch boot mode in BIOS"
fi

if have mokutil; then
  SB=$(mokutil --sb-state 2>&1)
  if echo "$SB" | grep -qi "enabled"; then
    info "Secure Boot is ENABLED — fine for Ubuntu/Debian, but turn it OFF for HAOS"
  else
    info "Secure Boot: ${SB}"
  fi
fi

# Dead CMOS battery usually shows up as an RTC reset to an old date
RTC=$(hwclock -r 2>/dev/null)
[[ -z "$RTC" && -r /sys/class/rtc/rtc0/date ]] && RTC="$(cat /sys/class/rtc/rtc0/date) $(cat /sys/class/rtc/rtc0/time) UTC"
info "Hardware clock (RTC): ${RTC:-unreadable} | System: $(date)"
RTC_YEAR=$(echo "$RTC" | grep -oE '20[0-9]{2}' | head -1)
if [[ -n "${RTC_YEAR:-}" && "$RTC_YEAR" -lt 2024 ]]; then
  warn "RTC year is ${RTC_YEAR} — CMOS battery may be dead (BIOS settings won't persist)"
fi

if have fwupdmgr; then
  echo; echo "--- fwupd (firmware updates available via LVFS) ---"
  timeout 90 fwupdmgr refresh --force >/dev/null 2>&1
  timeout 90 fwupdmgr get-updates --no-unreported-check 2>&1 | tee "$OUT/fwupd.txt" | tail -n 25
  info "Mini-PC brands often post BIOS updates only on their own site — check there too"
fi

# =============================================================================
hdr "4. Drives — SMART health + short self-test"
# =============================================================================
# Internal disks only: skip USB (the live stick), optical, loop, zram
mapfile -t DISKS < <(lsblk -dnpo NAME,TYPE,TRAN | awk '$2=="disk" && $3!="usb" {print $1}' | grep -vE 'zram|loop')
if [[ ${#DISKS[@]} -eq 0 ]]; then
  fail "No internal drives detected! (check BIOS SATA/NVMe settings or seat the drive)"
fi

if have smartctl; then
  for d in "${DISKS[@]}"; do
    echo "  Starting short self-test on $d ..."
    smartctl -t short "$d" >/dev/null 2>&1 || info "$d: self-test not supported / could not start"
  done
  SELFTEST_STARTED=$(date +%s)
else
  warn "smartctl not available — drive checks skipped"
fi
echo "  (self-tests run in the background; results collected after the stress test)"

# =============================================================================
hdr "5. PCI devices & drivers (NICs, Wi-Fi, GPU)"
# =============================================================================
lspci -nnk > "$OUT/lspci.txt" 2>&1
lsusb > "$OUT/lsusb.txt" 2>&1
grep -E "Ethernet|Network|Wireless|VGA|Display" "$OUT/lspci.txt" | sed 's/^/    /'

# Flag important devices with no driver bound
lspci -k 2>/dev/null | awk '
  /^[0-9a-f]/ { if (dev!="" && !drv) print dev; dev=$0; drv=0; next }
  /Kernel driver in use/ { drv=1 }
  END { if (dev!="" && !drv) print dev }' > "$OUT/no-driver.txt"
while read -r line; do
  [[ -z "$line" ]] && continue
  if echo "$line" | grep -qiE "Ethernet|Network|Wireless|VGA|Display|Audio|NVMe|SATA"; then
    warn "No driver loaded for: $line"
  fi
done < "$OUT/no-driver.txt"

echo; echo "--- Network links ---"
ip -br link | tee "$OUT/net-links.txt"
for nic in $(ip -br link | awk '$1!="lo"{print $1}'); do
  if [[ -d /sys/class/net/$nic/wireless ]]; then
    info "Wi-Fi adapter present: $nic"
  elif [[ -e /sys/class/net/$nic/device ]]; then
    SPEED=$(ethtool "$nic" 2>/dev/null | awk -F': ' '/Speed:/{print $2}')
    LINK=$(ethtool "$nic" 2>/dev/null | awk -F': ' '/Link detected:/{print $2}')
    DRV=$(ethtool -i "$nic" 2>/dev/null | awk -F': ' '/^driver:/{print $2}')
    if [[ "$LINK" == "yes" ]]; then
      pass "Ethernet $nic ($DRV): link up at ${SPEED}"
      [[ "$SPEED" == "100Mb/s" || "$SPEED" == "10Mb/s" ]] && warn "$nic negotiated only ${SPEED} — bad cable/port?"
    else
      info "Ethernet $nic ($DRV): no link (plug in a cable to test the port)"
    fi
  fi
done

# =============================================================================
hdr "6. Kernel errors since boot (pre-stress)"
# =============================================================================
journalctl -k -b -p err --no-pager > "$OUT/kernel-errors-pre.txt" 2>&1
grep -iE "firmware.*(failed|missing)|direct firmware load" "$OUT/kernel-errors-pre.txt" "$LOG" 2>/dev/null \
  | sort -u | head -5 | while read -r l; do info "Firmware note: ${l:0:150}"; done
ERRS_PRE=$(grep -vc "^-- " "$OUT/kernel-errors-pre.txt" 2>/dev/null); ERRS_PRE=${ERRS_PRE:-0}
info "Kernel error-level messages before stress: ${ERRS_PRE} (see kernel-errors-pre.txt; a few ACPI warnings are normal)"
HWERR_RE='machine check|mce: |hardware error|AER: (Corrected|Uncorrected|Multiple)|corrected error|uncorrect'
dmesg 2>/dev/null | grep -iE "$HWERR_RE" | grep -viE "AER: enabled|_OSC" > "$OUT/hw-errors-pre.txt"
if [[ -s "$OUT/hw-errors-pre.txt" ]]; then
  warn "Hardware error messages already in dmesg (MCE/PCIe AER) — see hw-errors-pre.txt"
fi

# =============================================================================
hdr "7. Thermal + stability stress test (${STRESS_MIN} min)"
# =============================================================================
cpu_temp() {
  local h n best="" f v m=0
  for h in /sys/class/hwmon/hwmon*; do
    n=$(cat "$h/name" 2>/dev/null)
    case "$n" in coretemp|k10temp|zenpower|cpu_thermal) best="$h"; break ;; esac
  done
  if [[ -n "$best" ]]; then
    for f in "$best"/temp*_input; do v=$(cat "$f" 2>/dev/null) || continue; (( v > m )) && m=$v; done
  else
    for f in /sys/class/thermal/thermal_zone*/temp; do
      v=$(cat "$f" 2>/dev/null) || continue
      (( v > m && v < 125000 )) && m=$v
    done
  fi
  echo $(( m / 1000 ))
}
avg_mhz(){ awk '/cpu MHz/{s+=$4;n++} END{ if(n) printf "%d", s/n; else print 0 }' /proc/cpuinfo; }
throttle_count(){
  local t=0 f v
  for f in /sys/devices/system/cpu/cpu*/thermal_throttle/{package,core}_throttle_count; do
    [[ -r "$f" ]] && v=$(cat "$f") && t=$(( t + v ))
  done
  echo $t
}

IDLE_T=$(cpu_temp); IDLE_F=$(avg_mhz); THR0=$(throttle_count)
info "Idle CPU temp: ${IDLE_T}°C, avg clock ${IDLE_F} MHz"

if have stress-ng; then
  echo "  Running stress-ng on all threads + 40% RAM for ${STRESS_MIN} min (fans will spin up)..."
  echo "time,temp_c,avg_mhz" > "$OUT/stress-thermals.csv"
  stress-ng --cpu 0 --vm 2 --vm-bytes 40% --verify \
            --timeout "${STRESS_MIN}m" --metrics-brief > "$OUT/stress-ng.txt" 2>&1 &
  SPID=$!
  MAX_T=0; MIN_F=999999; SUM_F=0; N=0
  while kill -0 "$SPID" 2>/dev/null; do
    T=$(cpu_temp); F=$(avg_mhz)
    echo "$(date +%T),$T,$F" >> "$OUT/stress-thermals.csv"
    (( T > MAX_T )) && MAX_T=$T
    if (( N > 3 )); then (( F < MIN_F )) && MIN_F=$F; SUM_F=$((SUM_F+F)); fi
    N=$((N+1))
    printf "\r  elapsed %3ds | CPU %3d°C (max %3d) | avg clock %5d MHz " $((N*10)) "$T" "$MAX_T" "$F"
    sleep 10
  done
  wait "$SPID"; SRC=$?
  echo
  THR1=$(throttle_count)
  LOADED=$(( N > 4 ? SUM_F / (N - 4) : 0 ))
  info "Under load: max ${MAX_T}°C, sustained avg clock ${LOADED} MHz (min ${MIN_F} MHz)"

  if (( SRC != 0 )) || grep -qE "failed: [1-9]|verification|FAIL" "$OUT/stress-ng.txt"; then
    fail "stress-ng reported errors/verification failures — possible RAM or CPU instability (see stress-ng.txt)"
  else
    pass "stress-ng completed ${STRESS_MIN} min with no errors"
  fi

  if   (( MAX_T >= 98 )); then fail "CPU reached ${MAX_T}°C — cooling problem (clean fan/heatsink, repaste)"
  elif (( MAX_T >= 90 )); then warn "CPU reached ${MAX_T}°C — running hot; consider cleaning/repasting"
  else pass "CPU peak temperature ${MAX_T}°C is OK"; fi

  if (( THR1 > THR0 )); then
    warn "Thermal throttling events during test: $((THR1 - THR0)) (some is normal on fanless/N100 units; lots = cooling issue)"
  fi
  [[ -n "${CPU_MAX_MHZ:-}" ]] || CPU_MAX_MHZ=$(lscpu | awk -F: '/CPU max MHz/{printf "%d",$2}')
  if [[ -n "$CPU_MAX_MHZ" && "$CPU_MAX_MHZ" -gt 0 && "$LOADED" -gt 0 ]]; then
    PCT=$(( LOADED * 100 / CPU_MAX_MHZ ))
    info "Sustained all-core clock = ${PCT}% of max boost (${CPU_MAX_MHZ} MHz). Below ~40% suggests heavy throttling."
    (( PCT < 40 )) && warn "Sustained clock very low (${PCT}% of max) — likely thermal or power-limit throttling"
  fi
else
  warn "stress-ng not available — stress test skipped"
fi

# =============================================================================
hdr "8. Drive SMART results"
# =============================================================================
if have smartctl && [[ ${#DISKS[@]} -gt 0 ]]; then
  WAITED=$(( $(date +%s) - ${SELFTEST_STARTED:-0} ))
  if (( WAITED < 150 )); then echo "  waiting $((150 - WAITED))s for self-tests to finish..."; sleep $((150 - WAITED)); fi

  for d in "${DISKS[@]}"; do
    name=$(basename "$d")
    smartctl -x "$d" > "$OUT/smart-$name.txt" 2>&1
    MODEL=$(grep -m1 -E "Model Number|Device Model" "$OUT/smart-$name.txt" | cut -d: -f2- | xargs)
    SIZE=$(lsblk -dno SIZE "$d")
    echo; echo "  --- $d : ${MODEL:-unknown} ($SIZE) ---"

    if grep -q "SMART overall-health self-assessment test result: PASSED" "$OUT/smart-$name.txt" \
       || grep -q "SMART Health Status: OK" "$OUT/smart-$name.txt"; then
      pass "$name: SMART overall health PASSED"
    elif grep -qE "overall-health.*FAILED|Health Status:.*FAIL" "$OUT/smart-$name.txt"; then
      fail "$name: SMART overall health FAILED — replace this drive"
    else
      warn "$name: SMART health status unknown (drive may not support SMART)"
    fi

    if [[ "$d" == *nvme* ]]; then
      g(){ grep -m1 "$1" "$OUT/smart-$name.txt" | cut -d: -f2 | tr -dc '0-9'; }
      USED=$(g "Percentage Used"); MEDIA=$(g "Media and Data Integrity Errors")
      POH=$(g "Power On Hours"); UNSAFE=$(g "Unsafe Shutdowns"); SPARE=$(g "Available Spare:")
      CRIT=$(grep -m1 "Critical Warning" "$OUT/smart-$name.txt" | awk '{print $NF}')
      WRITTEN=$(grep -m1 "Data Units Written" "$OUT/smart-$name.txt" | grep -oE '\[.*\]')
      info "$name: wear ${USED:-?}% used, ${POH:-?} power-on hours, written ${WRITTEN:-?}, spare ${SPARE:-?}%, unsafe shutdowns ${UNSAFE:-?}"
      [[ -n "$USED"  && "$USED"  -ge 80 ]] && fail "$name: ${USED}% of rated endurance used"
      [[ -n "$USED"  && "$USED"  -ge 30 && "$USED" -lt 80 ]] && warn "$name: ${USED}% of rated endurance used"
      [[ -n "$MEDIA" && "$MEDIA" -gt 0 ]] && fail "$name: ${MEDIA} media/data integrity errors"
      [[ -n "$CRIT"  && "$CRIT" != "0x00" ]] && fail "$name: NVMe critical warning flag set (${CRIT})"
    else
      a(){ awk -v id="$1" '$1==id {print $10; exit}' "$OUT/smart-$name.txt" | tr -dc '0-9'; }
      REALLOC=$(a 5); PEND=$(a 197); UNC=$(a 198); REPUNC=$(a 187); export REPUNC; POH=$(a 9); CRC=$(a 199)
      info "$name: ${POH:-?} power-on hours, realloc ${REALLOC:-?}, pending ${PEND:-?}, uncorrectable ${UNC:-?}, CRC errs ${CRC:-?}"
      for pair in "REALLOC:reallocated sectors" "PEND:pending sectors" "UNC:offline uncorrectable" "REPUNC:reported uncorrectable"; do
        var=${pair%%:*}; label=${pair#*:}; val=${!var:-}
        [[ -n "$val" && "$val" -gt 0 ]] && fail "$name: ${val} ${label}"
      done
      [[ -n "$CRC" && "$CRC" -gt 0 ]] && warn "$name: ${CRC} interface CRC errors (often a loose/bad SATA cable or connector)"
      WEAR=$(grep -m1 -iE "Wear_Leveling_Count|Percent_Lifetime_Remain|Media_Wearout_Indicator|SSD_Life_Left" "$OUT/smart-$name.txt" | awk '{print $4}')
      [[ "$WEAR" =~ ^[0-9]+$ ]] || WEAR=""
      [[ -n "$WEAR" ]] && info "$name: SSD life indicator (normalized, 100 = new): $((10#$WEAR))"
      [[ -n "$WEAR" && $((10#$WEAR)) -le 20 ]] && fail "$name: SSD nearly worn out"
    fi

    ST=$(sed -n '/Self-test [Ll]og/,/^$/p' "$OUT/smart-$name.txt" | grep -m1 -E "Short|Extended|Offline")
    if echo "$ST" | grep -qi "without error"; then
      pass "$name: short self-test completed without error"
    elif echo "$ST" | grep -qiE "fail|error|abort"; then
      fail "$name: self-test result: $(echo "$ST" | xargs)"
    elif echo "$ST" | grep -qi "progress"; then
      info "$name: self-test still running — check later with: sudo smartctl -l selftest $d"
    else
      info "$name: no self-test result recorded"
    fi
    [[ -n "${MODEL:-}" ]] && echo "$MODEL" | grep -qiE "^(SSD|NVMe SSD)?\s*[0-9]+GB$|generic|KingFast|Goldenfir|Netac|Walram|AirDisk" \
      && warn "$name: no-name/budget drive (${MODEL}) — fine for testing, consider replacing for a 24/7 server"
  done
fi

# =============================================================================
hdr "9. RAM test (memtester, in-OS)"
# =============================================================================
if [[ $RUN_MEM == 1 ]] && have memtester; then
  AVAIL_MB=$(awk '/MemAvailable/{printf "%d", $2/1024}' /proc/meminfo)
  TEST_MB=$(( AVAIL_MB * 60 / 100 ))
  echo "  Testing ${TEST_MB} MB (60% of free RAM), 1 pass. Roughly 1–3 min per GB..."
  # memtester draws a progress spinner with backspaces, which bloats a saved
  # log to ~2 MB. Keep the raw output only long enough to clean it up.
  memtester "${TEST_MB}M" 1 > "$OUT/memtester.raw" 2>&1; MRC=$?
  tr '\b\r' '\n\n' < "$OUT/memtester.raw" \
    | sed -E 's/[\\|/-]{2,}//g; s/[[:space:]]+$//' \
    | grep -avE '^[[:space:]]*((setting|testing)[[:space:]]*)?[0-9]*[[:space:]]*$' \
    | grep -av '^[\\|/-]$' \
    | awk 'held != "" { print held " " $0; held = ""; next } /^  .*:$/ { held = $0; next } { print } END { if (held != "") print held }' \
    > "$OUT/memtester.txt"
  rm -f "$OUT/memtester.raw"
  if (( MRC == 0 )) && ! grep -q "FAILURE" "$OUT/memtester.txt"; then
    pass "memtester: ${TEST_MB} MB passed"
  else
    fail "memtester reported errors — bad RAM likely (see memtester.txt)"
  fi
  info "For a full RAM check, also boot MemTest86+ from its own USB (memtest.org) and run 1+ passes"
else
  info "memtester skipped — run MemTest86+ from its own USB for a thorough RAM test"
fi

# =============================================================================
hdr "10. Post-stress hardware error check"
# =============================================================================
dmesg 2>/dev/null | grep -iE "$HWERR_RE|I/O error|nvme.*timeout|ata[0-9].*(error|reset)" | grep -viE "AER: enabled|_OSC" > "$OUT/hw-errors-post.txt"
NEW=$(( $(wc -l < "$OUT/hw-errors-post.txt") - $(wc -l < "$OUT/hw-errors-pre.txt") ))
if (( NEW > 0 )); then
  fail "${NEW} new hardware/IO error messages appeared during testing — see hw-errors-post.txt"
else
  pass "No new hardware, PCIe or disk I/O errors during testing"
fi
have sensors && sensors > "$OUT/sensors-final.txt" 2>&1

# =============================================================================
if [[ $UPLOAD == 1 ]] && have hw-probe; then
  hdr "11. hw-probe compatibility report"
  hw-probe -all -upload 2>&1 | tee "$OUT/hw-probe.txt" | tail -n 5
  info "Open the probe URL above to see per-device Linux driver status"
fi

# =============================================================================
#  SUMMARY
# =============================================================================
ELAPSED=$(( ($(date +%s) - START_TS) / 60 ))
{
  echo "=================================================================="
  echo " MINI PC QC SUMMARY — $(date)   (took ${ELAPSED} min)"
  echo " $(dmidecode -s system-manufacturer 2>/dev/null) $(dmidecode -s system-product-name 2>/dev/null)"
  echo " ${CPU_MODEL} | ${MEM_GB} GB RAM | BIOS ${BIOS_DATE:-?}"
  echo "=================================================================="
  if   (( ${#FAIL[@]} > 0 )); then echo " VERDICT: ✗ PROBLEMS FOUND — review FAIL items before trusting this box"
  elif (( ${#WARN[@]} > 0 )); then echo " VERDICT: ⚠ USABLE, with caveats — review WARN items"
  else                              echo " VERDICT: ✓ ALL CHECKS PASSED"; fi
  echo
  (( ${#FAIL[@]} )) && { echo "FAIL (${#FAIL[@]}):"; printf '  ✗ %s\n' "${FAIL[@]}"; echo; }
  (( ${#WARN[@]} )) && { echo "WARN (${#WARN[@]}):"; printf '  ⚠ %s\n' "${WARN[@]}"; echo; }
  (( ${#PASS[@]} )) && { echo "PASS (${#PASS[@]}):"; printf '  ✓ %s\n' "${PASS[@]}"; echo; }
  (( ${#INFO[@]} )) && { echo "INFO:"; printf '  • %s\n' "${INFO[@]}"; echo; }
  echo "Manual checks this script can't do:"
  echo "  • BIOS: no supervisor password / corporate lock (Computrace/Absolute)"
  echo "  • BIOS: set 'Restore on AC power loss' = Power On (for a 24/7 server)"
  echo "  • Unplug overnight, confirm BIOS time & settings persist (CMOS battery)"
  echo "  • Test every USB port, video output, and the power button"
  echo "  • MemTest86+ from its own USB for a full RAM pass"
  echo
  echo "Full logs: $OUT"
  echo "Live USB reminder: copy this folder to another drive before rebooting!"
} | tee "$OUT/SUMMARY.txt"

[[ -n "${SUDO_USER:-}" ]] && chown -R "$SUDO_USER": "$OUT"
