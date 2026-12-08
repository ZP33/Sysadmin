#!/bin/bash
# Add a user to the central directory. Run on dir. No change on any other VM is needed.
#   ldap-useradd <uid> <group|-> <public-key-file>
#   ldap-useradd dave admins /tmp/dave.pub      -> dave can SSH + sudo everywhere
# Then set a password (needed for sudo):  ldap-passwd dave
set -euo pipefail
[ $# -eq 3 ] || { echo "usage: $0 <uid> <group|-> <pubkey-file>"; exit 1; }
uid=$1 group=$2 key=$(cat "$3")
. /etc/ldap/lab.env      # LDAP_BASE, LDAP_ADMIN_DN, LDAP_ADMIN_PW (root-only file)
next=$(ldapsearch -LLL -x -D "$LDAP_ADMIN_DN" -w "$LDAP_ADMIN_PW" -b "ou=people,$LDAP_BASE" \
        '(objectClass=posixAccount)' uidNumber | awk '/^uidNumber:/{print $2}' | sort -n | tail -1)
next=$(( ${next:-10000} + 1 ))
ldapadd -x -D "$LDAP_ADMIN_DN" -w "$LDAP_ADMIN_PW" <<LDIF
dn: uid=$uid,ou=people,$LDAP_BASE
objectClass: inetOrgPerson
objectClass: posixAccount
objectClass: shadowAccount
objectClass: ldapPublicKey
uid: $uid
cn: $uid
sn: $uid
uidNumber: $next
gidNumber: 10000
homeDirectory: /home/$uid
loginShell: /bin/bash
sshPublicKey: $key
LDIF
if [ "$group" != "-" ]; then
  ldapmodify -x -D "$LDAP_ADMIN_DN" -w "$LDAP_ADMIN_PW" <<LDIF
dn: cn=$group,ou=groups,$LDAP_BASE
changetype: modify
add: memberUid
memberUid: $uid
LDIF
fi
echo "added $uid (uidNumber $next) to ${group}. Set a password: ldap-passwd $uid"
