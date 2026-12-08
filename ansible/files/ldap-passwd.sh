#!/bin/bash
# Set a user's password in the directory. Run on dir.
#   ldap-passwd dave                      # asks for it twice
#   echo 'secret' | ldap-passwd dave      # from stdin (scripts)
set -euo pipefail
[ $# -eq 1 ] || { echo "usage: $0 <uid>"; exit 1; }
. /etc/ldap/lab.env
dn="uid=$1,ou=people,$LDAP_BASE"
if [ -t 0 ]; then
  ldappasswd -x -D "$LDAP_ADMIN_DN" -w "$LDAP_ADMIN_PW" -S "$dn"
else
  f=$(mktemp); trap 'rm -f "$f"' EXIT
  head -n 1 | tr -d '\n' > "$f"
  ldappasswd -x -D "$LDAP_ADMIN_DN" -w "$LDAP_ADMIN_PW" -T "$f" "$dn"
fi
echo "password set for $1"
