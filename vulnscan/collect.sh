#!/bin/bash
# Runs ON THE SERVER via: ssh host 'bash -s' < collect.sh   (read-only: no installs, no writes except /tmp-free stdout)
# Output lines (TAB-separated):  T <target> <kind> <info>  |  P <target> <ecosystem> <name> <version> <where>
PYINV=$(cat <<'PY'
__PYINV__
PY
)
osinfo() { . "$1" 2>/dev/null; echo "${ID}:${VERSION_ID}"; }
dpkg_list() {   # source package + source version (what OSV Debian/Ubuntu records use)
  dpkg-query -W -f='${db:Status-Abbrev}\t${source:Package}\t${source:Version}\t${Package}\n' 2>/dev/null | awk -F'\t' '$1 ~ /^ii/ {print $2"\t"$3"\t"$4}' | sort -u -k1,2
}
ecos() { case "$1" in debian:*) echo "Debian:${1#debian:}";; ubuntu:24.04) echo "Ubuntu:24.04:LTS";; ubuntu:22.04) echo "Ubuntu:22.04:LTS";; ubuntu:20.04) echo "Ubuntu:20.04:LTS";; ubuntu:*) echo "Ubuntu:${1#ubuntu:}";; *) echo "";; esac; }

# Odoo config hygiene (values are never printed): admin_passwd hashed/plain/default/missing, list_db, proxy_mode
odoo_conf_awk() {   # stdin = config text; $1 = target, $2 = file
  awk -v t="$1" -v f="$2" -F'=' '
      function trim(x){gsub(/^[ \t]+|[ \t\r]+$/,"",x); return x}
      /^[ \t]*admin_passwd/ {v=trim(substr($0,index($0,"=")+1)); ap=(v=="")?"empty":(v ~ /^\$pbkdf2/)?"hashed":(v=="admin")?"DEFAULT(admin)":(length(v)<12)?"plain-short(<12)":"plain"}
      /^[ \t]*list_db/ {ld=trim($2)} /^[ \t]*proxy_mode/ {pm=trim($2)} /^[ \t]*dbfilter/ {df="set"}
      END {printf "T\t%s\todoo_conf\t%s admin_passwd=%s list_db=%s proxy_mode=%s dbfilter=%s\n", t, f, ap?ap:"missing(default admin)", ld?ld:"default(True)", pm?pm:"False", df?df:"none"}'
}

# ---- host
os=$(osinfo /etc/os-release); eco=$(ecos "$os")
printf 'T\thost\tos\t%s kernel=%s reboot_required=%s\n' "$os" "$(uname -r)" "$([ -f /var/run/reboot-required ] && echo yes || echo no)"
[ -n "$eco" ] && dpkg_list | awk -v e="$eco" -F'\t' '{print "P\thost\t" e "\t" $1 "\t" $2 "\tdpkg:" $3}'
# python interpreters on host: system + venvs of systemd services
pys="$(command -v python3 2>/dev/null)"
for u in $(systemctl list-units --type=service --state=running --no-legend 2>/dev/null | awk '{print $1}'); do
  ex=$(systemctl show -p ExecStart --value "$u" 2>/dev/null | grep -oE 'argv\[\]=[^;]+' | head -1 | cut -d= -f2-)
  case "$ex" in *python*|*odoo*|*gunicorn*|*uvicorn*|*celery*)
    set -- $ex; bin=$1; py=""
    case "$(basename "$bin")" in python*) py=$bin;; esac
    # "python3 /opt/odoo/odoo-bin": interpreter is argv[0]; "/opt/odoo/odoo-bin": take its shebang; venv: python next to it
    [ -z "$py" ] && [ -f "$bin" ] && py=$(head -c 200 "$bin" 2>/dev/null | head -1 | sed -n 's/^#! *//p' | awk '{if ($1 ~ /env$/) print $2; else print $1}')
    [ -n "$py" ] && [ "${py#/}" = "$py" ] && py=$(command -v "$py")
    [ -z "$py" ] && for c in "$(dirname "$bin")/python3" "$(dirname "$bin")/python"; do [ -x "$c" ] && { py=$c; break; }; done
    [ -n "$py" ] && [ -x "$py" ] && { pys="$pys $py"; printf 'T\thost\tservice\t%s python=%s exec=%s\n' "$u" "$py" "$bin"; }
    conf=$(echo "$ex" | grep -oE '(-c|--config)[ =][^ ]+' | head -1 | sed -E 's/^(-c|--config)[ =]//')
    [ -n "$conf" ] && { cat "$conf" 2>/dev/null || sudo -n cat "$conf" 2>/dev/null; } | odoo_conf_awk host "$conf";;
  esac
done
# virtualenvs anywhere usual (supervisor/pm2/cron apps): */pyvenv.cfg
for v in $(find /opt /srv /home /var/www /usr/local -maxdepth 5 -name pyvenv.cfg 2>/dev/null | head -50); do
  [ -x "$(dirname "$v")/bin/python3" ] && pys="$pys $(dirname "$v")/bin/python3"
done
for py in $(for p in $pys; do readlink -f "$p" >/dev/null && echo "$p"; done | sort -u); do
  printf 'T\thost\tpython\t%s %s\n' "$py" "$("$py" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null)"
  "$py" -c "$PYINV" 2>/dev/null | awk -v p="$py" -F'\t' '{print "P\thost\tPyPI\t" $1 "\t" $2 "\t" p ":" $3}'
done

# ---- containers
command -v docker >/dev/null || exit 0
for c in $(docker ps --format '{{.Names}}'); do
  img=$(docker inspect -f '{{.Config.Image}}' "$c")
  cos=$(docker exec "$c" sh -c '. /etc/os-release 2>/dev/null; echo "$ID:$VERSION_ID"' 2>/dev/null)
  wd=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$c" 2>/dev/null)
  printf 'T\t%s\tcontainer\timage=%s os=%s compose=%s\n' "$c" "$img" "$cos" "$wd"
  docker exec "$c" sh -c 'for f in /etc/odoo/odoo.conf /etc/odoo/*.conf /etc/odoo-server.conf; do [ -f "$f" ] && { echo "$f"; break; }; done' 2>/dev/null | while read -r f; do
    docker exec "$c" cat "$f" 2>/dev/null | odoo_conf_awk "$c" "$f"
  done
  ce=$(ecos "$cos")
  if [ -n "$ce" ]; then
    docker exec "$c" sh -c "dpkg-query -W -f='\${db:Status-Abbrev}\t\${source:Package}\t\${source:Version}\t\${Package}\n' 2>/dev/null" \
      | awk -F'\t' '$1 ~ /^ii/ {print $2"\t"$3"\t"$4}' | sort -u -k1,2 \
      | awk -v t="$c" -v e="$ce" -F'\t' '{print "P\t" t "\t" e "\t" $1 "\t" $2 "\tdpkg:" $3}'
  elif [ "${cos%%:*}" = alpine ]; then
    docker exec "$c" sh -c 'apk info -v 2>/dev/null' | sed -E 's/^(.+)-([0-9][^-]*-r[0-9]+)$/\1\t\2/' \
      | awk -v t="$c" -v v="${cos#alpine:}" -F'\t' 'NF==2 {split(v,a,"."); print "P\t" t "\tAlpine:v" a[1] "." a[2] "\t" $1 "\t" $2 "\tapk"}'
  fi
  for py in $(docker exec "$c" sh -c 'for p in python3 python /usr/local/bin/python3 /opt/*/bin/python3 /opt/*/*/bin/python3; do command -v $p 2>/dev/null; done' 2>/dev/null | sort -u); do
    printf 'T\t%s\tpython\t%s %s\n' "$c" "$py" "$(docker exec "$c" "$py" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null)"
    docker exec -i "$c" "$py" - 2>/dev/null <<<"$PYINV" | awk -v t="$c" -v p="$py" -F'\t' '{print "P\t" t "\tPyPI\t" $1 "\t" $2 "\t" p ":" $3}'
  done
done
