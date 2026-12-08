#!/bin/sh
# Chargers online per replica, through HAProxy (/n1/ /n2/ /n3/ = one replica each).
#   ocpp-status [lb-address]
LB=${1:-127.0.0.1}
total=0
for n in 1 2 3; do
  c=$(curl -s -m 3 "http://$LB/n$n/api/status" | python3 -c 'import json,sys; print(json.load(sys.stdin)["online"])' 2>/dev/null || echo down)
  echo "node$n: $c chargers online"
  [ "$c" = down ] || total=$((total + c))
done
echo "total: $total"
