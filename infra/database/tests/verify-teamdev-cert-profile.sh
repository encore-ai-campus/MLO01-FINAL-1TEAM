#!/usr/bin/env bash
set -euo pipefail
umask 077
fixture=$(mktemp -d)
trap 'rm -f -- "$fixture"/{ca.key,ca.crt,leaf.key,leaf.csr,leaf.crt}; rmdir -- "$fixture"' EXIT
openssl req -x509 -newkey rsa:2048 -noenc -days 1 -subj '/CN=Disposable fixture CA' \
    -addext 'basicConstraints=critical,CA:TRUE' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$fixture/ca.key" -out "$fixture/ca.crt" 2>/dev/null
openssl req -new -newkey rsa:2048 -noenc -subj '/CN=db01.example.invalid' \
    -keyout "$fixture/leaf.key" -out "$fixture/leaf.csr" 2>/dev/null
openssl x509 -req -in "$fixture/leaf.csr" -CA "$fixture/ca.crt" -CAkey "$fixture/ca.key" \
    -set_serial 1 -days 1 -extfile infra/database/teamdev-tls.ext.example \
    -extensions server_cert -out "$fixture/leaf.crt"
openssl verify -CAfile "$fixture/ca.crt" -purpose sslserver \
    -verify_hostname db01.example.invalid "$fixture/leaf.crt"
if openssl verify -CAfile "$fixture/ca.crt" -purpose sslserver \
    -verify_hostname different.example.invalid "$fixture/leaf.crt"; then exit 1; fi
if openssl verify -CAfile "$fixture/ca.crt" -purpose sslclient "$fixture/leaf.crt"; then exit 1; fi
echo 'PASS: server certificate profile, wrong-name and client-purpose rejection'
