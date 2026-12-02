#!/usr/bin/env bash
set -euo pipefail
umask 077
export LC_ALL=C
ca=${PKI_CA_FILE:-/etc/office-manlab/pki/root-ca.crt}
crl_url=${PKI_CRL_URL:-http://pki.officemanlab.com:8081/root-ca.crl}
output=${PKI_TEXTFILE_DIR:-/var/lib/node_exporter/textfile_collector}
work=$(mktemp -d)
sample=''
trap 'rm -f -- "$work/crl.der"; rmdir -- "$work"; if [[ -n "$sample" ]]; then rm -f -- "$sample"; fi' EXIT

ca_end=$(openssl x509 -in "$ca" -noout -enddate)
ca_expiry=$(date -u -d "${ca_end#notAfter=}" +%s)
now=$(date +%s)
crl_expiry=''
valid=0
# HTTP transport is intentional for the CRL. The Root CA verifies the CRL signature.
if curl --fail --silent --show-error --proto '=http,https' --max-time 15 \
        --max-filesize 1048576 --output "$work/crl.der" "$crl_url" &&
   verification=$(openssl crl -inform DER -in "$work/crl.der" -noout -verify \
       -CAfile "$ca" -no-CApath -no-CAstore 2>&1) &&
   grep -Fxq 'verify OK' <<<"$verification"; then
    last=$(openssl crl -inform DER -in "$work/crl.der" -noout -lastupdate)
    next=$(openssl crl -inform DER -in "$work/crl.der" -noout -nextupdate)
    if crl_start=$(date -u -d "${last#lastUpdate=}" +%s 2>/dev/null) &&
       crl_expiry=$(date -u -d "${next#nextUpdate=}" +%s 2>/dev/null) &&
       (( crl_start <= now && now < crl_expiry )); then
        valid=1
    fi
fi

sample=$(mktemp "$output/.pki-monitor.XXXXXXXX")
{
    printf 'pki_root_ca_expiry_timestamp_seconds %s\n' "$ca_expiry"
    if [[ -n $crl_expiry ]]; then printf 'pki_crl_expiry_timestamp_seconds %s\n' "$crl_expiry"; fi
    printf 'pki_crl_valid %s\npki_last_check_timestamp_seconds %s\n' "$valid" "$now"
} >"$sample"
chmod 0644 "$sample"
mv -fT -- "$sample" "$output/pki.prom"
sample=''
