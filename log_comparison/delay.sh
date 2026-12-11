#!/usr/bin/env bash

set -euo pipefail

ACTION=${1:-add}
DELAY=${2:-50ms}
JITTER=${3:-50ms}

PLC="spire-plc-1"
PLC_IP="192.168.101.108"

REPLICAS=(spire1B spire2B spire3B spire4B)

REPLICA_IPS=(
    192.168.101.201
    192.168.101.202
    192.168.101.203
    192.168.101.204
)

# Execute traffic control commands inside a container
tc_exec() {
    local container="$1"
    shift
    docker exec -u 0 "$container" tc "$@"
}

# Initialize two traffic classes:
# 1:1 -> Normal traffic
# 1:2 -> Delayed traffic
setup_qdisc() {
    local container="$1"

    tc_exec "$container" qdisc replace dev eth0 \
        root handle 1: prio bands 2 \
        priomap 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0

    tc_exec "$container" qdisc add dev eth0 \
        parent 1:2 handle 20: netem \
        limit 10000 delay "$DELAY" "$JITTER"
}

# Route packets matching a destination IP to netem
add_filter() {
    local container="$1"
    local destination="$2"

    tc_exec "$container" filter add dev eth0 \
        protocol ip parent 1: prio 1 u32 \
        match ip dst "$destination/32" \
        flowid 1:2
}

case "$ACTION" in
    add)
        # PLC1 -> Group B
        setup_qdisc "$PLC"

        for ip in "${REPLICA_IPS[@]}"; do
            add_filter "$PLC" "$ip"
        done

        # Group B -> PLC1
        for replica in "${REPLICAS[@]}"; do
            setup_qdisc "$replica"
            add_filter "$replica" "$PLC_IP"
        done

        echo "Bidirectional random delay configured."
        echo "Delay: $DELAY, Jitter: $JITTER"
        ;;

    remove)
        for container in "$PLC" "${REPLICAS[@]}"; do
            tc_exec "$container" qdisc del dev eth0 root
        done

        echo "Network delays removed."
        ;;

    show)
        for container in "$PLC" "${REPLICAS[@]}"; do
            echo "===== $container ====="
            tc_exec "$container" -s qdisc show dev eth0
            tc_exec "$container" filter show dev eth0 parent 1:
        done
        ;;

    *)
        echo "Usage: $0 {add|remove|show} [delay] [jitter]"
        exit 1
        ;;
esac