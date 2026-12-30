#!/bin/bash
# Local Development Environment Setup (First-Time Only)
# Creates Kind cluster with all required components
# Usage: ./scripts/setup-local.sh

set -e

echo "╔════════════════════════════════════════════════════════════════╗"
echo "║       🔧 Local Development Setup (First-Time Only)             ║"
echo "╚════════════════════════════════════════════════════════════════╝"
echo ""

# Check prerequisites
echo "📋 Checking prerequisites..."
command -v kind >/dev/null 2>&1 || { echo "❌ kind not found. Install: https://kind.sigs.k8s.io/"; exit 1; }
command -v kubectl >/dev/null 2>&1 || { echo "❌ kubectl not found"; exit 1; }
command -v docker >/dev/null 2>&1 || { echo "❌ Docker not found"; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "❌ jq not found. Install: brew install jq"; exit 1; }
echo "✅ Prerequisites OK"
echo ""

# Check if cluster already exists
if kind get clusters 2>/dev/null | grep -q "^opensre$"; then
    echo "⚠️  Kind cluster 'opensre' already exists!"
    echo ""
    read -p "Delete and recreate? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        echo "🗑️  Deleting existing cluster..."
        kind delete cluster --name opensre
    else
        echo "Cancelled. Using existing cluster."
        kubectl config use-context kind-opensre
        echo ""
        echo "⏩ Skipping to component setup..."
        echo ""
        SKIP_CLUSTER=true
    fi
fi

# Step 1: Create Kind cluster
if [ "$SKIP_CLUSTER" != "true" ]; then
    echo "1️⃣  Creating Kind cluster..."
    echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    ./k8s/setup-kind.sh
    echo "✅ Kind cluster created"
    echo ""
fi

# Prefer the root .env, then sre-agent/.env
if [ -f "../.env" ]; then
    echo "  Using root .env file"
    ENV_FILE="../.env"
elif [ -f ".env" ]; then
    echo "  Using sre-agent/.env file"
    ENV_FILE=".env"
else
    echo "❌ .env file not found!"
    echo ""
    echo "Copy .env.example to .env in the repo root and set at least:"
    echo "  ANTHROPIC_API_KEY=sk-ant-..."
    echo "  INVESTIGATE_AUTH_TOKEN=...   # openssl rand -hex 32"
    echo "  SANDBOX_TOKEN_SECRET=...     # openssl rand -hex 32"
    echo ""
    exit 1
fi

source "$ENV_FILE"

# The router exits at startup with shorter values, including the .env.example placeholder
if [ "${#INVESTIGATE_AUTH_TOKEN}" -lt 32 ] || [ "${#SANDBOX_TOKEN_SECRET}" -lt 32 ] || \
   [ "$INVESTIGATE_AUTH_TOKEN" = "$SANDBOX_TOKEN_SECRET" ]; then
    echo "❌ $ENV_FILE needs INVESTIGATE_AUTH_TOKEN and SANDBOX_TOKEN_SECRET: 32+ characters each, and different."
    echo "   Generate each with: openssl rand -hex 32"
    exit 1
fi

# Step 2: Install Sandbox Router
echo "2️⃣  Building and deploying Sandbox Router..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

kubectl create secret generic opensre-jwt-secret \
    --from-literal=INVESTIGATE_AUTH_TOKEN="${INVESTIGATE_AUTH_TOKEN}" \
    --from-literal=SANDBOX_TOKEN_SECRET="${SANDBOX_TOKEN_SECRET}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null

docker build -q -f sandbox-router/Dockerfile -t sandbox-router:kind .
kind load docker-image sandbox-router:kind --name opensre

sed 's|IMAGE_PLACEHOLDER|sandbox-router:kind|' sandbox-router/sandbox_router.yaml | kubectl apply -f -
# Pick up a rebuilt image or changed secret when setup is re-run
kubectl rollout restart deployment/sandbox-router-deployment
kubectl rollout status deployment/sandbox-router-deployment --timeout=60s

echo "✅ Sandbox Router deployed"
echo ""

# Step 3: Deploy Service Patcher
echo "3️⃣  Deploying service patcher..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
kubectl apply -f k8s/service-patcher.yaml
kubectl wait --for=condition=available --timeout=30s deployment/sandbox-service-patcher 2>/dev/null || true
echo "✅ Service patcher deployed"
echo ""

# Step 4: Create secrets
echo "4️⃣  Creating secrets..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Check for at least one LLM API key (or allow none for local models)
if [ -z "$ANTHROPIC_API_KEY" ] && [ -z "$GEMINI_API_KEY" ] && [ -z "$OPENAI_API_KEY" ]; then
    echo "⚠️  No LLM API keys set in .env"
    echo "   You can use local models (e.g., Ollama) or add one of:"
    echo "   - ANTHROPIC_API_KEY for Claude"
    echo "   - GEMINI_API_KEY for Gemini"
    echo "   - OPENAI_API_KEY for GPT"
    echo "   The credential-proxy will route requests based on available keys."
    echo ""
    read -p "Continue without API keys? (y/N) " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        exit 1
    fi
    echo "  ℹ️  Continuing without LLM API keys (local models only)"
else
    if [ -n "$ANTHROPIC_API_KEY" ]; then
        echo "  ✓ Anthropic API key configured"
    fi
    if [ -n "$GEMINI_API_KEY" ]; then
        echo "  ✓ Gemini API key configured"
    fi
    if [ -n "$OPENAI_API_KEY" ]; then
        echo "  ✓ OpenAI API key configured"
    fi
    echo "  ✓ LLM provider: Claude SDK with credential-proxy for multi-LLM routing"
fi

kubectl create secret generic opensre-secrets \
    --from-literal=anthropic-api-key="${ANTHROPIC_API_KEY}" \
    --from-literal=laminar-api-key="${LMNR_PROJECT_API_KEY:-}" \
    --from-literal=coralogix-api-key="${CORALOGIX_API_KEY:-}" \
    --from-literal=coralogix-domain="${CORALOGIX_DOMAIN:-}" \
    --from-literal=datadog-api-key="${DATADOG_API_KEY:-}" \
    --from-literal=datadog-app-key="${DATADOG_APP_KEY:-}" \
    --from-literal=datadog-site="${DATADOG_SITE:-datadoghq.com}" \
    --from-literal=prometheus-url="${PROMETHEUS_URL:-}" \
    --from-literal=alertmanager-url="${ALERTMANAGER_URL:-}" \
    --from-literal=grafana-url="${GRAFANA_URL:-}" \
    --from-literal=grafana-api-key="${GRAFANA_API_KEY:-}" \
    --from-literal=sentry-auth-token="${SENTRY_AUTH_TOKEN:-}" \
    --from-literal=sentry-organization="${SENTRY_ORGANIZATION:-}" \
    --from-literal=sentry-project="${SENTRY_PROJECT:-}" \
    --from-literal=elasticsearch-url="${ELASTICSEARCH_URL:-}" \
    --from-literal=elasticsearch-index="${ELASTICSEARCH_INDEX:-logs-*}" \
    --from-literal=loki-url="${LOKI_URL:-}" \
    --from-literal=splunk-host="${SPLUNK_HOST:-}" \
    --from-literal=splunk-token="${SPLUNK_TOKEN:-}" \
    --from-literal=splunk-port="${SPLUNK_PORT:-8089}" \
    --from-literal=github-token="${GITHUB_TOKEN:-}" \
    --from-literal=github-app-id="${GITHUB_APP_ID:-}" \
    --from-literal=github-private-key-b64="${GITHUB_PRIVATE_KEY_B64:-}" \
    --from-literal=github-webhook-secret="${GITHUB_WEBHOOK_SECRET:-}" \
    --from-literal=github-installation-id="${GITHUB_INSTALLATION_ID:-}" \
    --from-literal=github-repository="${GITHUB_REPOSITORY:-}" \
    --from-literal=slack-bot-token="${SLACK_BOT_TOKEN:-}" \
    --from-literal=slack-default-channel="${SLACK_DEFAULT_CHANNEL:-}" \
    --from-literal=pagerduty-api-key="${PAGERDUTY_API_KEY:-}" \
    --from-literal=aws-access-key-id="${AWS_ACCESS_KEY_ID:-}" \
    --from-literal=aws-secret-access-key="${AWS_SECRET_ACCESS_KEY:-}" \
    --from-literal=aws-region="${AWS_REGION:-us-west-2}" \
    --from-literal=database-url="${DATABASE_URL:-}" \
    --from-literal=history-db-path="${HISTORY_DB_PATH:-~/.opensre/history.db}" \
    --from-literal=remediation-log-path="${REMEDIATION_LOG_PATH:-~/.opensre/logs/remediation.log}" \
    --from-literal=gemini-api-key="${GEMINI_API_KEY:-}" \
    --from-literal=openai-api-key="${OPENAI_API_KEY:-}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null

echo "✅ Secrets created"
echo ""

# Step 5: Deploy credential proxy (Envoy + credential-resolver)
echo "5️⃣  Deploying credential proxy..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Create opensre-prod namespace (where credential-resolver runs)
kubectl create namespace opensre-prod 2>/dev/null || true

# Copy secrets to opensre-prod namespace (credential-resolver needs them)
kubectl delete secret opensre-secrets -n opensre-prod 2>/dev/null || true
kubectl get secret opensre-secrets -n default -o json | \
    jq '.metadata.namespace = "opensre-prod" | del(.metadata.resourceVersion, .metadata.uid, .metadata.creationTimestamp)' | \
    kubectl create -f - >/dev/null 2>&1 || true

# Build credential-resolver image
echo "Building credential-resolver image..."
docker build -q -t credential-resolver:local ./credential-proxy

# Load into Kind
echo "Loading credential-resolver into Kind..."
kind load docker-image credential-resolver:local --name opensre

# Deploy credential-resolver
echo "Deploying credential-resolver..."
kubectl apply -f credential-proxy/k8s/deployment-local.yaml
kubectl apply -f credential-proxy/k8s/service-local.yaml

# Wait for credential-resolver to be ready
kubectl rollout status deployment/credential-resolver -n opensre-prod --timeout=60s

# Deploy envoy config ConfigMap (in default namespace where sandboxes run)
echo "Deploying envoy proxy config..."
kubectl apply -f credential-proxy/k8s/configmap-envoy-local.yaml

echo "✅ Credential proxy deployed"
echo ""

# Step 6: Deploy sandbox template (without gVisor for local dev)
echo "6️⃣  Deploying sandbox template..."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
# Remove gVisor runtimeClassName for local dev (not available in Kind)
grep -v "runtimeClassName" k8s/sandbox-template.yaml | kubectl apply -f - >/dev/null
echo "✅ Sandbox template deployed"
echo ""

# Final summary
echo "╔════════════════════════════════════════════════════════════════╗"
echo "║          ✅ Local Development Setup Complete!                  ║"
echo "╚════════════════════════════════════════════════════════════════╝"
echo ""
echo "📊 What was installed:"
echo "  ✅ Kind cluster (opensre)"
echo "  ✅ agent-sandbox controller"
echo "  ✅ Sandbox Router"
echo "  ✅ Service patcher"
echo "  ✅ Credential proxy (Envoy + credential-resolver)"
echo "  ✅ Sandbox template"
echo "  ✅ Secrets"
echo ""
echo "🚀 Next steps:"
echo "  1. Run: make dev"
echo "  2. Test with curl"
echo "  3. Press Ctrl+C to stop and cleanup"
echo ""
echo "💡 You only need to run this setup script once."
echo "   From now on, just use 'make dev' to start testing."
echo ""

