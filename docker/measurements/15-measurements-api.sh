#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
# The main nginx entrypoint only expands *.template files; expand this include first.
envsubst '${MEASUREMENTS_COLLECTOR}' < /etc/nginx/measurement-api.conf > /etc/nginx/conf.d/measurement-api.inc
