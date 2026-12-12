#!/usr/bin/env bash
# Runs as root before the others: makes the shop's CA and a certificate of woo.test that it signed, which the
# tests trust, and gives the shop's setup and the bench the folders they write to.
set -euo pipefail

certs=/shared/certs
if [[ ! -f $certs/woo.test.crt ]]; then
	mkdir -p $certs
	openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=Conduit Test Shop CA" \
		-keyout $certs/ca.key -out $certs/ca.crt \
		-addext "basicConstraints=critical,CA:TRUE" \
		-addext "keyUsage=critical,keyCertSign,cRLSign" 2>/dev/null
	openssl req -newkey rsa:2048 -nodes -subj "/CN=woo.test" \
		-keyout $certs/woo.test.key -out $certs/woo.test.csr 2>/dev/null
	openssl x509 -req -in $certs/woo.test.csr -CA $certs/ca.crt -CAkey $certs/ca.key -CAcreateserial \
		-days 3650 -out $certs/woo.test.crt -extfile <(printf '%s\n' \
			"subjectAltName=DNS:woo.test" \
			"basicConstraints=critical,CA:FALSE" \
			"keyUsage=critical,digitalSignature,keyEncipherment" \
			"extendedKeyUsage=serverAuth" \
			"authorityKeyIdentifier=keyid,issuer") 2>/dev/null
	rm $certs/woo.test.csr $certs/ca.key
	# nginx's workers read the key as nginx
	chmod 644 $certs/*
fi

# The fpm image's www-data writes the shop's URL and key, the bench image's frappe the bench
mkdir -p /shared/shop
chown 33:33 /shared/shop
chown 1000:1000 /home/frappe/benches
