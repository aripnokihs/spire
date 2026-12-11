# Expanding Spire Topology to Support PLCs on different IP address

---

## Contents

1. Creating a Customized Topology with Multiple PLC Sites on Spire
2. Multiple PLC Sites on Digital Twins
3. Enabling Data Collector on Digital Twins
4. Log Comparison and Delay Experiments

---

## Creating a Customized Topology with Multiple PLC Sites on Spire

Python scripts in `scripts` can assist generating a new Spire topology with multiple IP address for PLCs, the desired arragement of hosts are specified using `json` files. For example, `scripts/conf/conf_4_mod.json` lists multiple PLC proxies sites as follows (other components omitted):

```json
  "proxies": [
    {
      "host": "host7",
      "ip": "192.168.101.107",
      "rtus": [0, 1, 2, 3, 4]
    },
    {
      "host": "host8",
      "ip": "192.168.101.108",
      "rtus": [5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19]
    }
  ],
```

Each host for PLC/RTUs has a designated host name, ip address, and the specific rtus under it in an array.

To generate configuration files required by Spire for this expanded topology, run in respective directory:

```bash
python3 gen_conf_mod.py <path_to_json_config>

# For example:

python3 gen_conf_mod.py ./conf/conf_4_mod.json
```

The config file includes a `conf_suffix` field. The script will generate its
output in `conf/conf_<conf_suffix>`.

To build with Docker, run from top directory:
```bash
docker build --build-arg CONF_DIR=scripts/conf/<specific_conf_dir> -t spire-img .

# For example

docker build \
  -f docker/Dockerfile \
  --build-arg CONF_DIR=scripts/conf/conf_4m \
  -t spire-img \
  .
```
and to bring up the config:
```bash
docker compose -f scripts/conf/<specific_conf_dir>/docker-compose.yml --profile full up -d

# For example:

docker compose -f scripts/conf/conf_4m/docker-compose.yml --profile full up -d
```

and take it down:
```bash
docker compose -f scripts/conf/<specific_conf_dir>/docker-compose.yml --profile full down

# For example: 

docker compose -f scripts/conf/conf_4m/docker-compose.yml --profile full down
```

Check `scripts` for more details. The modification should presever existing Spire execution behaviors.

## Multiple PLC Sites on Digital Twins

Similar to the previous section, the python scripts in `twin_scripts` require a pre-configured `json` file. It only needs to be a Spire configuration, as the scripts can automatically expand the congigurations to digital twins.

### Preparing Configurations

`gen_twin_dir.py` in the main Spire directory creates a new `twin` directory, and puts two copies of the spire folder into it (A and B).

Run with:
```bash
python gen_twin_dir.py
```

`twin_scripts/gen_twin.py` takes a json file for a Spire supported topology and copies the configuration into different twin configurations with port and ip paddings. It also copies the docker container activation python script `run_client_twin.py` and `run_replical_twin.py` into the twins, creates a `docker-compose.yml` into `twin/spireA/scripts/conf/conf_twins`, and a `Dockerfile` in the `twin` directory.

### Running Twins

Run from `spire` (project root):

Follow the docker commands below:
```bash
python3 twin_scripts/gen_twin.py <config_file_path> <num_twins>
docker build -f twins/Dockerfile -t spire-img twins
docker compose -f twins/spireA/scripts/conf/conf_twins/docker-compose.yml --profile full up -d

# For example:

python3 twin_scripts/gen_twin.py twin_scripts/conf_4_mod.json 2
docker build -f twins/Dockerfile -t spire-img twins
docker compose -f twins/spireA/scripts/conf/conf_twins/docker-compose.yml --profile full up -d
```

To shut down containers:

```bash
docker compose -f twins/spireA/scripts/conf/conf_twins/docker-compose.yml --profile full down
```

To clear docker build cache:

```bash
docker builder prune -a -f
```

Check `docker-compose.yml` generated to verify the arrangements sites when running digital twins. Currently, this version uses the Spire version of the HMIs and does not activate data collector or switcher.

## Enabling Data Collector on Digital Twins

For full collection of logs, dedicated HMI versions for proxy have to be used. `io_process.cpp` currently supports hard-coded options between `JHU` and `pnnl` scenario, which means only one HMI can be run at a time. The port will be mapped to `localhost:5051` all the time.

To create configurations for this case, use `twin_scripts/gen_twin_proxy.py`, having same expectations for arguments as the previous section. The corresponding `twin_scripts/run_client_twin_proxy.py` hard codes to only starting the `JHU` HMI in the specified docker container. If changing the hard coded `io_process.cpp`, this file also needs to be changed. 

Data collector is run in the same container as HMI, to copy data collector logs, use the following command to copy to `local_logs`:
```bash
docker cp spire-hmi_A:/twins/spireA/logs/data_collector_logs/. ./local_logs
```

## Log Comparison and Delay Experiments

### Apply Delay

Log comparison requires the installation of `monpoly` in a Linux enviroment. See: https://bitbucket.org/monpoly/monpoly/src/master/

`log_comparison/delay.sh` is a bash script that applies bidirectional delay between one site of PLCs and a twin. 

```bash
./delay.sh add <mean_delay> <delay_jitter>

# For example:

./delay.sh add 250ms 100ms # Mean one way delay of 250ms with a fluctuation of 100ms (bidirectional application)
```

Verify **roundtrip** delay by running:

```bash
docker exec spire-plc-1 ping -c 20 192.168.101.201

# Response:
PING 192.168.101.201 (192.168.101.201) 56(84) bytes of data.
64 bytes from 192.168.101.201: icmp_seq=1 ttl=64 time=469 ms
64 bytes from 192.168.101.201: icmp_seq=2 ttl=64 time=483 ms
64 bytes from 192.168.101.201: icmp_seq=3 ttl=64 time=427 ms
```

The script is currently hard coded to adding delays between specific IP addresses and containers.

### Compare Logs

`log_comparison` contains `log_export.py` which is able to translate `.yaml` files generated by data collector into forms `monpoly` will accept. Relevant `monpoly` policy files will also be generated. To compare data logs by twins, compare the `spireA` and `spireB` files.

In the Linux enviroment, run:

```bash
python3 log_export.py <path_to_log1> <path_to_log2> \
    --out-dir ./monitor_export \
    --mirror HMI_PROXY_MAIN_MSG,HMI_PROXY_SHADOW_MSG \
    --window <max_window_for_comparison>


monpoly \
    -sig ./monitor_export/trace.sig \
    -formula ./monitor_export/mirror_hmi_proxy_main_msg_hmi_proxy_shadow_msg_either.mfotl \
    -log ./monitor_export/trace.log \
    > violations.txt
```

Violations will be generated and stored in `violations.txt`.

### Violations vs Window and Delay

Generated multiple pairs of logs using different delay parameters and ran `log_export.py` using different window sizes to derive the following graph.

Different lines represent a different mean delay time (and jitter). As comparison window is enlarged, the number of violations decreases. 

![alt text](log_comparison/image.png)