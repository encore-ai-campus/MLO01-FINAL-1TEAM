#!/usr/bin/env bash
set -euo pipefail
fixture=$(mktemp -d)
server=''
cleanup() {
    if [[ -n $server ]]; then kill "$server" 2>/dev/null || true; fi
    # Fixture lives on a disposable CI runner.
    rm -rf -- "$fixture"
}
trap cleanup EXIT
mkdir "$fixture/metrics" "$fixture/public"
openssl req -x509 -newkey rsa:2048 -noenc -days 365 -subj '/CN=Disposable CI Root/' \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$fixture/ca.key" -out "$fixture/root-ca.crt" >/dev/null 2>&1
touch "$fixture/index.txt"
printf '1000\n' >"$fixture/crlnumber"
cat >"$fixture/ca.cnf" <<EOF
[ca]
default_ca = fixture
[fixture]
database = $fixture/index.txt
private_key = $fixture/ca.key
certificate = $fixture/root-ca.crt
default_md = sha256
default_crl_days = 30
crlnumber = $fixture/crlnumber
EOF
openssl ca -batch -gencrl -config "$fixture/ca.cnf" -out "$fixture/crl.pem"
openssl crl -in "$fixture/crl.pem" -outform DER -out "$fixture/public/root-ca.crl"
python3 -m http.server 18081 --bind 127.0.0.1 --directory "$fixture/public" >"$fixture/http.log" 2>&1 &
server=$!
for attempt in $(seq 1 20); do
    if curl -fsS -o /dev/null http://127.0.0.1:18081/root-ca.crl; then break; fi
    test "$attempt" != 20
    sleep 1
done
export PKI_CA_FILE="$fixture/root-ca.crt" PKI_TEXTFILE_DIR="$fixture/metrics"
export PKI_CRL_URL=http://127.0.0.1:18081/root-ca.crl
bash infra/monitoring/pki/collect.sh
grep -qx 'pki_crl_valid 1' "$fixture/metrics/pki.prom"
grep -q '^pki_crl_expiry_timestamp_seconds [0-9]' "$fixture/metrics/pki.prom"
openssl crl -in "$fixture/crl.pem" -badsig -outform DER -out "$fixture/public/root-ca.crl"
bash infra/monitoring/pki/collect.sh
grep -qx 'pki_crl_valid 0' "$fixture/metrics/pki.prom"
printf 'not a CRL\n' >"$fixture/public/root-ca.crl"
bash infra/monitoring/pki/collect.sh
grep -qx 'pki_crl_valid 0' "$fixture/metrics/pki.prom"
if grep -q '^pki_crl_expiry' "$fixture/metrics/pki.prom"; then exit 1; fi
echo 'PASS: valid CRL accepted; wrong signature and invalid data rejected'

cat >"$fixture/site.json" <<'JSON'
{"pki":true,"targets":{"web-https":"https://web.example.invalid/","web-ui-health":"https://web.example.invalid/healthz","web-ui-ready":"https://web.example.invalid/readyz","pki-crl":"http://pki.example.invalid:8081/root-ca.crl","mon-system":"127.0.0.1:9100","dc-dns":"192.168.0.161:53","dc-dns-internal":"192.168.0.161:53","dc-dns-external":"192.168.0.161:53"},"dns":{"name":"_ldap._tcp.example.invalid.","type":"SRV","answer_pattern":"dc.fixture.invalid"}}
JSON
python3 infra/monitoring/render.py --site "$fixture/site.json" --output "$fixture/runtime"
python3 infra/monitoring/render.py --site "$fixture/no-site.json" --output "$fixture/without-pki"
test ! -e "$fixture/without-pki/pki-rules.yml"
jq -e '.modules.office_https.http.tls_config | .insecure_skip_verify == false and .ca_file == "/etc/pki/office-manlab/root-ca.crt"' "$fixture/runtime/blackbox.yml"
jq -e '.scrape_configs[] | select(.job_name=="http") | [.relabel_configs[] | select(.target_label=="__param_module" and .replacement=="office_https")] | length == 1' "$fixture/runtime/prometheus.yml"
jq -e '.modules.web_ui_https.http | .valid_status_codes == [200] and .tls_config.insecure_skip_verify == false' "$fixture/runtime/blackbox.yml"
jq -e '.scrape_configs[] | select(.job_name=="http") | any(.relabel_configs[]; .target_label=="__param_module" and .replacement=="web_ui_https")' "$fixture/runtime/prometheus.yml"
jq -e '.scrape_configs[] | select(.job_name=="linux") | .metric_relabel_configs[0].regex | test("pki_last_check_timestamp_seconds")' "$fixture/runtime/prometheus.yml"
jq -e '.scrape_configs[] | select(.job_name=="linux") | .metric_relabel_configs[0].regex | test("teamdev_db_schema_info")' "$fixture/runtime/prometheus.yml"
jq -e '.modules | .site_dns.dns.query_type == "SRV" and .dns_internal_a.dns.recursion_desired == false and .dns_external_a.dns.recursion_desired == true' "$fixture/runtime/blackbox.yml"
jq -e '.scrape_configs[] | select(.job_name=="dns") | [.relabel_configs[] | select(.source_labels==["check"]) | .replacement] | sort == ["dns_external_a","dns_internal_a"]' "$fixture/runtime/prometheus.yml"
jq -e '.uid=="infra-pki" and (.panels|length)==8 and all(.panels[]; .datasource.uid=="infra-prometheus")' infra/monitoring/grafana/dashboards/infra-pki.json
docker run --rm --entrypoint /bin/promtool -v "$fixture/runtime:/etc/monitoring:ro" \
    prom/prometheus:v3.5.3 check config /etc/monitoring/prometheus.yml
docker run --rm --entrypoint /bin/promtool -v "$PWD/infra/monitoring:/work:ro" -w /work \
    prom/prometheus:v3.5.3 test rules tests/rules.test.yml tests/pki-rules.test.yml
docker run --rm -v "$fixture/runtime:/etc/monitoring:ro" \
    -v "$fixture/root-ca.crt:/etc/pki/office-manlab/root-ca.crt:ro" \
    prom/blackbox-exporter:v0.27.0 --config.file=/etc/monitoring/blackbox.yml --config.check
systemd-analyze calendar '*:0/5' >/dev/null
