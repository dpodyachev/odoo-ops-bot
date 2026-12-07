#!/bin/bash
# External (black-box) check of a host from the outside: open TCP ports, banners/versions, TLS, Odoo exposure.
# Non-intrusive: TCP connect + ordinary HTTP GETs/TLS handshakes; no exploits, no brute force, no fuzzing.
#   ext_scan.sh <host> [domain1,domain2,...]   (domains = virtual hosts served by nginx on that host)
# Run only against our own / client-authorized hosts.
H=${1:?host}; DOMAINS=${2:-}
PORTS="21 22 23 25 53 80 110 111 135 139 143 389 443 445 465 587 631 993 995 1433 1521 2049 2375 2376 3000 3306 3389
5000 5432 5433 5601 5672 5900 5984 6379 6443 7000 8000 8008 8069 8072 8080 8081 8088 8443 8888 9000 9090 9100 9200 9300
10000 11211 15672 18069 18072 19999 27017 28069 28072 38069 38072 48069 48072 50000"
MONITOR="9090 9100 19999"
NOTEXPOSE="21 23 111 135 139 445 1433 1521 2049 2375 2376 3306 3389 5432 5433 5601 5672 5900 5984 6379 9200 9300 11211 15672 27017"
echo "# external scan of $H from $(hostname) — $(date -u +%F' '%H:%M) UTC"
echo
odoo_db() {  # database manager / db list exposure (only reads public pages)
  local u=$1 pg n
  pg=$(curl -s -m 8 "$u/web/database/manager")
  echo "$pg" | grep -q 'disabled by the administrator' && { echo "  - ok: $u database manager disabled (list_db = False)"; return; }
  echo "$pg" | grep -q 'master_pwd' && echo "  - ⚠ $u/web/database/manager is enabled (backup/drop/restore guarded only by admin_passwd) -> list_db = False and/or deny /web/database in nginx"
  n=$(curl -s -m 8 -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","method":"call","params":{}}' "$u/web/database/list" | grep -o '"result": *\[[^]]*\]' | grep -o '"[^"]*"' | grep -vc result)
  [ "${n:-0}" -gt 0 ] && echo "  - ⚠ $u/web/database/list discloses $n database name(s)"
}
open=()
for p in $PORTS; do
  timeout 3 bash -c "</dev/tcp/$H/$p" 2>/dev/null && open+=("$p")
done
echo "## Open TCP ports: ${open[*]:-none}"
for p in "${open[@]}"; do
  case " $NOTEXPOSE " in *" $p "*) echo "- ⚠ $p: database/admin service must not be reachable from the internet";; esac
  case " $MONITOR " in *" $p "*) echo "- ⚠ $p: monitoring endpoint (Prometheus/exporter/Netdata) open — usually no auth, restrict by firewall";; esac
done
echo
for p in "${open[@]}"; do
  case $p in
    22) b=$(timeout 5 bash -c "exec 3<>/dev/tcp/$H/22; read -r l <&3; echo \"\$l\"" 2>/dev/null | tr -d '\r')
        echo "- 22 ssh: ${b:-no banner}" ;;
    443|8443) ;;
    25|587|465|110|143|993|995|21) echo "- $p: mail/ftp service open — check it is intended" ;;
    *)  hdr=$(curl -s -m 6 -o /dev/null -D - "http://$H:$p/" 2>/dev/null | tr -d '\r')
        code=$(echo "$hdr" | awk 'NR==1{print $2}')
        srv=$(echo "$hdr" | awk -F': ' 'tolower($1)=="server"{print $2}')
        [ -z "$code" ] && { echo "- $p: open, not HTTP"; continue; }
        echo "- $p http: $code server=${srv:-?}"
        # Odoo fingerprints
        v=$(curl -s -m 6 -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","method":"call","params":{}}' \
            "http://$H:$p/web/webclient/version_info" 2>/dev/null | grep -o '"server_version": *"[^"]*"' | head -1)
        [ -n "$v" ] && echo "  - ⚠ Odoo answers directly on $p (bypasses nginx/TLS), $v"
        [ -n "$v" ] && odoo_db "http://$H:$p"
        ;;
  esac
done
echo
tls() {  # $1 = SNI name
  local n=$1 out end
  out=$(echo | timeout 8 openssl s_client -connect "$H:443" -servername "$n" 2>/dev/null)
  end=$(echo "$out" | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)
  local days=""; [ -n "$end" ] && days=$(( ($(date -d "$end" +%s) - $(date +%s)) / 86400 ))
  local proto; proto=$(echo "$out" | awk -F': *' '/Protocol *:/{print $2; exit}')
  local old=""
  for v in tls1 tls1_1; do
    echo | timeout 6 openssl s_client -connect "$H:443" -servername "$n" -$v 2>/dev/null | grep -q 'Cipher is [A-Z]' && old="$old $v"
  done
  local h; h=$(curl -s -m 8 -o /dev/null -D - "https://$n/web/login" --resolve "$n:443:$(getent hosts $H | awk '{print $1; exit}')" 2>/dev/null | tr -d '\r')
  local code; code=$(echo "$h" | awk 'NR==1{print $2}')
  local hsts; hsts=$(echo "$h" | grep -i '^strict-transport-security' >/dev/null && echo yes || echo no)
  local srv; srv=$(echo "$h" | awk -F': ' 'tolower($1)=="server"{print $2}')
  echo "- $n: cert ${days:-?} days left, $proto${old:+, ⚠ old TLS accepted:$old}, /web/login $code, HSTS=$hsts, server=${srv:-?}"
  [ -n "$days" ] && [ "$days" -lt 14 ] && echo "  - ⚠ certificate expires in $days days"
  case "$srv" in *[0-9]*) echo "  - server version disclosed (nginx: server_tokens off)";; esac
  odoo_db "https://$n"
}
if printf '%s\n' "${open[@]}" | grep -qx 443; then
  echo "## TLS / virtual hosts"
  for n in ${DOMAINS//,/ }; do tls "$n"; done
  [ -z "$DOMAINS" ] && tls "$H"
fi
exit 0
