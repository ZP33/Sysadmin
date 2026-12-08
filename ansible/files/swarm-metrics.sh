#!/bin/bash
# Writes Swarm state as Prometheus metrics for node_exporter's textfile collector.
# Runs on every manager. When one node is down, the other two still report it.
set -u
dir=/var/lib/prometheus/node-exporter
out=$dir/swarm.prom
tmp=$(mktemp "$dir/.swarm.prom.XXXXXX")
trap 'rm -f "$tmp"' EXIT

{
  echo "# HELP swarm_manager_query_ok 1 if 'docker node ls' worked on this manager (needs Raft quorum)"
  echo "# TYPE swarm_manager_query_ok gauge"
  if nodes=$(timeout 10 docker node ls --format '{{.Hostname}}|{{.Status}}|{{.Availability}}' 2>/dev/null); then
    echo "swarm_manager_query_ok 1"
    echo "# HELP swarm_node_ready 1 if the Swarm node status is Ready"
    echo "# TYPE swarm_node_ready gauge"
    while IFS='|' read -r host status avail; do
      [ -z "$host" ] && continue
      ready=0; [ "$status" = "Ready" ] && ready=1
      echo "swarm_node_ready{swarm_node=\"$host\",availability=\"$avail\"} $ready"
    done <<< "$nodes"
    echo "# HELP swarm_service_replicas_running Running tasks per service"
    echo "# TYPE swarm_service_replicas_running gauge"
    echo "# HELP swarm_service_replicas_desired Desired tasks per service"
    echo "# TYPE swarm_service_replicas_desired gauge"
    # Replicas column looks like "3/3" (may have extra text like "(max 1 per node)")
    timeout 10 docker service ls --format '{{.Name}}|{{.Replicas}}' 2>/dev/null |
    while IFS='|' read -r name reps; do
      reps=${reps%% *}
      echo "swarm_service_replicas_running{service=\"$name\"} ${reps%/*}"
      echo "swarm_service_replicas_desired{service=\"$name\"} ${reps#*/}"
    done
  else
    echo "swarm_manager_query_ok 0"
  fi
} > "$tmp"

chmod 644 "$tmp"
mv "$tmp" "$out"
trap - EXIT
