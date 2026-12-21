# k8s-platform

Kubernetes platform project: microservices on Kubernetes with Helm, GitOps (ArgoCD), Prometheus/Grafana monitoring and autoscaling. Local cluster with kind, later a cloud demo.

## Run locally
kind create cluster --config kind-config.yaml
kubectl apply -f k8s/
