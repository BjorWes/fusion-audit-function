#!/usr/bin/env bash
# -----------------------------------------------------------------------------
# Deploy fusion-audit-collector to OCI Functions
#
# Prerequisites:
#   - OCI CLI configured (oci session authenticate / API key)
#   - Fn CLI installed (https://github.com/fnproject/cli)
#   - Docker running (for building the function image)
#   - OCIR auth token (generate in OCI Console → User Settings → Auth Tokens)
#
# Usage:
#   ./deploy.sh d <OCI_PROFILE>          # deploys to dev with version bump (default)
#   ./deploy.sh d <OCI_PROFILE> bump     # explicit version bump
#   ./deploy.sh d <OCI_PROFILE> no-bump  # deploy without version bump
#   ./deploy.sh d                        # deploys to dev using DEFAULT profile and bump
# -----------------------------------------------------------------------------
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --- Arguments ----------------------------------------------------------------
ENV="${1:-d}"
OCI_PROFILE="${2:-DEFAULT}"
DEPLOY_MODE="${3:-bump}"
OCI_OPTS=(--profile "$OCI_PROFILE")

case "$DEPLOY_MODE" in
  bump|no-bump)
    ;;
  *)
    echo "ERROR: Unknown deploy mode '$DEPLOY_MODE'. Valid: bump, no-bump"
    exit 1
    ;;
esac

case "$ENV" in
  d)
    APP_NAME="fusionaudit-application-dev"
    COMPARTMENT_OCID="ocid1.compartment.oc1..<DEV_COMPARTMENT_OCID>"
    ;;
  t)
    APP_NAME="fusionaudit-application-test"
    COMPARTMENT_OCID="ocid1.compartment.oc1..<TEST_COMPARTMENT_OCID>"
    ;;
  *)
    echo "ERROR: Unknown environment '$ENV'. Valid: d, t"
    exit 1
    ;;
esac

# --- OCI configuration -------------------------------------------------------
REGION="${OCI_REGION:-<OCI_REGION>}"
OCIR_DOMAIN="ocir.${REGION}.oci.oraclecloud.com"
TENANCY_NAMESPACE="${OCI_TENANCY_NAMESPACE:-<TENANCY_NAMESPACE>}"

ensure_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    echo "ERROR: docker command not found. Install Docker Desktop or Colima + docker CLI."
    exit 1
  fi

  if docker info >/dev/null 2>&1; then
    return 0
  fi

  if command -v colima >/dev/null 2>&1; then
    echo "==> Docker daemon not available. Trying to start Colima..."
    colima start
  fi

  if ! docker info >/dev/null 2>&1; then
    echo "ERROR: Cannot connect to Docker daemon. Start Docker Desktop or run 'colima start' and retry."
    exit 1
  fi
}

ensure_docker

# --- Set Fn context -----------------------------------------------------------
echo "==> Configuring Fn context for $ENV ($APP_NAME)"
if ! fn list contexts | awk 'NR>1 {print ($1=="*") ? $2 : $1}' | grep -x "$REGION" >/dev/null; then
  fn create context "$REGION" --provider oracle
fi
# "fn use context" exits non-zero when the context is already the current one.
fn use context "$REGION" 2>/dev/null || true
fn update context oracle.profile "$OCI_PROFILE"
fn update context oracle.compartment-id "$COMPARTMENT_OCID"
fn update context api-url "https://functions.${REGION}.oci.oraclecloud.com"
fn update context registry "${OCIR_DOMAIN}/${TENANCY_NAMESPACE}/functions"

# --- Docker login to OCIR -----------------------------------------------------
echo "==> Logging in to OCIR (${OCIR_DOMAIN})"

# Resolve current user's email from the OCI profile
if [[ -z "${OCI_USER_EMAIL:-}" ]]; then
  USER_OCID="$(grep -A10 "^\[${OCI_PROFILE}\]" ~/.oci/config | grep "^user" | head -1 | cut -d= -f2 | tr -d ' ')"
  OCI_USER_EMAIL="$(oci iam user get "${OCI_OPTS[@]}" --user-id "$USER_OCID" --query 'data.email' --raw-output)"
fi
echo "    User: ${TENANCY_NAMESPACE}/${OCI_USER_EMAIL}"

read -rsp "Enter OCIR auth token: " AUTH_TOKEN
echo

docker login "${OCIR_DOMAIN}" \
  -u "${TENANCY_NAMESPACE}/${OCI_USER_EMAIL}" \
  --password-stdin <<< "$AUTH_TOKEN"

unset AUTH_TOKEN

# --- Deploy -------------------------------------------------------------------
echo "==> Deploying function to app: $APP_NAME (mode: $DEPLOY_MODE)"
cd "$SCRIPT_DIR"
if [[ "$DEPLOY_MODE" == "no-bump" ]]; then
  fn deploy --app "$APP_NAME" --no-bump
else
  fn deploy --app "$APP_NAME"
fi

echo "==> Done. Function deployed to $APP_NAME ($ENV)"
