#!/bin/zsh
source .env
JOB_ID=mig-0ac8353a0e8f
# uv run gosmart-graphite migrate plan --src "$GOSMART_GS_STORAGE_ROOT_URI_LOCAL" --dst "$GOSMART_GS_STORAGE_ROOT_URI"
# uv run gosmart-graphite migrate start --src "$GOSMART_GS_STORAGE_ROOT_URI_LOCAL" --dst "$GOSMART_GS_STORAGE_ROOT_URI" --workers 4 --verify-mode zero_egress
# uv run gosmart-graphite migrate reconcile --src "$GOSMART_GS_STORAGE_ROOT_URI_LOCAL" --dst "$GOSMART_GS_STORAGE_ROOT_URI"
# uv run gosmart-graphite migrate rollback "$JOB_ID" --confirm
# This actually rolls back
uv run gosmart-graphite migrate start --src "$GOSMART_GS_STORAGE_ROOT_URI" --dst "$GOSMART_GS_STORAGE_ROOT_URI_LOCAL" --workers 4 --verify-mode zero_egress

