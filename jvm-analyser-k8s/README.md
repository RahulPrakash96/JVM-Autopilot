# JVM Analyser Kubernetes Deployment

## Prerequisites

1. Access to a Kubernetes cluster
2. Your Anthropic API key (`sk-ant-...`)
3. GCS service account JSON key file (for downloading diagnostic files)
4. (Optional) Grafana API key if using Grafana integration
5. (Optional) Slack bot configuration if using Slack integration

## Setup Instructions

### 1. Create the namespace

```bash
kubectl apply -f namespace.yaml
```

### 2. Update and create the ConfigMap

Edit `configmap.yaml` and update:
- `SLACK_BOT_URL`, `SLACK_BOT_USER_ID`, `SLACK_BOT_USER_NAME`, `SLACK_BOT_CHANNEL_NAME` if using Slack
- `GRAFANA_URL`, `GRAFANA_DATASOURCE_UID` if using Grafana
- `PROMETHEUS_URL` if the in-cluster watcher needs to query Prometheus

Then apply:
```bash
kubectl apply -f configmap.yaml
```

### 3. Update the Secret with your credentials

Edit `secret.yaml` and replace:
- `sk-ant-...` with your actual Anthropic API key
- The entire `GCS_SA_KEY_JSON` object with your actual GCS service account key
- (Optional) `GRAFANA_API_KEY` if using Grafana integration

Then apply:
```bash
kubectl apply -f secret.yaml
```

### 4. Deploy the application

```bash
kubectl apply -f deployment.yaml
kubectl apply -f service.yaml
```

### 5. Verify deployment

```bash
# Check pod status
kubectl get pods -n tools

# Check service
kubectl get svc -n tools

# View logs
kubectl logs -n tools -l app=jvm-analyser
```

## Accessing the Application

From within the cluster, jvm-analyser is accessible at:
- HTTP: `http://jvm-analyser.tools:8080`
- Web UI: `http://jvm-analyser.tools:8080/`
- REST API: `http://jvm-analyser.tools:8080/api/analyze`

For external access, you can port-forward:
```bash
kubectl port-forward -n tools svc/jvm-analyser 8080:8080
```

Then access at `http://localhost:8080`

## Configuration

Environment variables are set in `deployment.yaml`:
- `ANTHROPIC_API_KEY` - Claude API key (from secret)
- `GCS_SA_KEY_JSON` - GCS service account key (from secret)

## Configuration Reference

All configuration comes from two sources:

**ConfigMap** (`configmap.yaml`) — Non-sensitive configuration:
- `PORT` — Listen port (default: 8080)
- `TRIGGER_TIMEOUT_SECONDS` — Timeout for diagnostic collection (default: 1200)
- `SLACK_BOT_URL`, `SLACK_BOT_USER_ID`, etc. — Slack integration (optional)
- `GRAFANA_URL`, `GRAFANA_DATASOURCE_UID` — Grafana integration (optional)
- `PROMETHEUS_URL` — Prometheus access for in-cluster watcher (optional)

**Secret** (`secret.yaml`) — Sensitive credentials:
- `ANTHROPIC_API_KEY` — Claude API key (required)
- `GCS_SA_KEY_JSON` — GCS service account credentials (required)
- `GRAFANA_API_KEY` — Grafana API key (optional)

## Cleanup

To remove all resources:
```bash
kubectl delete -f deployment.yaml
kubectl delete -f service.yaml
kubectl delete -f configmap.yaml
kubectl delete -f secret.yaml
kubectl delete -f namespace.yaml
```
